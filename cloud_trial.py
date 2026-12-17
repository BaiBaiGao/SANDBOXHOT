"""v08d cloud adapter: one slot of the frozen v08 trial, one pass per push, resumable.

- runner.py next to this file is a byte-identical copy of the frozen v08 runner (digest-checked);
  plan.py is a stub without prompts or cards. The frozen runner decides everything that matters:
  job order, skipping finished jobs, the trial retry allowance, the cap, parsing, and stopping at
  the first non-ok answer. This adapter never retries and never decides a failure.
- The real request bodies arrive only in Secret METRO_PACK (xz, base64); the ledgers of shards
  started in an earlier pass only in Secrets METRO_STATE_i. Both are checked against digests and
  the frozen signatures committed in expected.json before any network step ("verify") and again
  before sending ("run"). A key other than the bound holder's key stops the job before any request.
- Before every request all ledgers of the pass are sealed to a local X25519 public key
  (checkpoint), so a killed step still leaves the record of every request that may have been sent;
  without a checkpoint no request is sent. The last seal after the pass is marked final. No
  symmetric key lives in the cloud. Ledgers are read from their committed files (no reliance on
  SQLite's serialize API), checked by a self-test before any network step.
- A pass ends cleanly at the committed deadline (passed to the frozen runner as its expiry, so no
  event is written for a job that is not sent). Nothing is printed; only the exit code is visible.
"""
import base64, hashlib, hmac, json, lzma, os, shutil, sqlite3, sys, tempfile, time, zlib

HERE = os.path.dirname(os.path.abspath(__file__))
MAGIC = b'V08D1'
CASES = ('A', 'B', 'C', 'E')
LIMIT = 16 * 1024 * 1024
CODES = {'source': 10, 'pack': 11, 'signature': 12, 'binding': 13, 'attempt': 14, 'env': 15, 'state': 16,
         'stopped': 20, 'paused': 21, 'seal': 30, 'other': 40}


class Abort(Exception):
    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


class CheckpointError(Exception):
    """The ledger could not be sealed before a request; the request is not sent."""


def sha(b):
    return hashlib.sha256(b).hexdigest()


def canonical(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def read(name):
    with open(os.path.join(HERE, name), 'rb') as f:
        return f.read()


def expected():
    try:
        exp = json.loads(read('expected.json'))
        if sorted(exp['sources']) != ['cloud_trial.py', 'plan.py', 'runner.py']:
            raise Abort('source')
        for name, want in sorted(exp['sources'].items()):
            if sha(read(name)) != want:
                raise Abort('source')
        if exp['version'] != 'v08d' or type(exp['slot']) is not int or type(exp['pass']) is not int:
            raise Abort('source')
        if sorted(exp['sigs']) != list(CASES) or sorted(exp['sizes']) != list(CASES):
            raise Abort('source')
        order = [s['case'] for s in exp['run']]
        if not order or order != [c for c in CASES if c in order]:
            raise Abort('source')
        for s in exp['run']:
            if type(s['cap']) is not int or not 0 < s['cap'] <= exp['sizes'][s['case']] + 4 or len(s['approval']) != 64:
                raise Abort('source')
        for k in ('expires', 'deadline'):
            if type(exp[k]) not in (int, float):
                raise Abort('source')
        parts = exp['state_parts']
        if type(parts) is not int or not 0 <= parts <= 8 or (parts == 0) != (exp['state_sha'] is None):
            raise Abort('source')
        if not set(exp['state_cases']) <= set(order) or (parts == 0) != (not exp['state_cases']):
            raise Abort('source')
        if not exp['owner'] or not exp['nonce'] or not exp['check'] or not exp['machine'] or not exp['freeze']:
            raise Abort('source')
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise Abort('source')
    return exp


def unpack(text, want, kind):
    """base64 -> xz -> the exact bytes whose digest was committed."""
    try:
        packed = base64.b64decode(text, validate=True)
        d = lzma.LZMADecompressor(format=lzma.FORMAT_XZ)
        raw = d.decompress(packed, max_length=LIMIT)
        if not d.eof or d.unused_data or len(raw) >= LIMIT or sha(raw) != want:
            raise Abort(kind)
        return json.loads(raw)
    except (ValueError, TypeError, lzma.LZMAError):
        raise Abort(kind)


def environment(exp):
    if os.environ.get('GITHUB_RUN_ATTEMPT') != '1':
        raise Abort('attempt')
    key = os.environ.get('TONGJI_API_KEY', '')
    pack = os.environ.get('METRO_PACK', '')
    parts = [os.environ.get(f'METRO_STATE_{i}', '') for i in range(exp['state_parts'])]
    if len(key) < 12 or not pack or not all(parts) or os.environ.get(f'METRO_STATE_{exp["state_parts"]}'):
        raise Abort('env')
    return key, pack, ''.join(parts)


def frozen_signature(case, slot, url, jobs):
    """Same construction as v08 plan.signature('trial', case, slot, jobs)."""
    h = hashlib.sha256(canonical(['v08', 'trial', case, slot, url]))
    for t, m, p, r in jobs:
        h.update(canonical([t['key'], r, p, t['body']]))
    return h.hexdigest()


def jobs_from(pack, exp, url, models):
    obj = unpack(pack, exp['pack_sha'], 'pack')
    try:
        if sorted(obj) != list(CASES):
            raise Abort('pack')
        out = {}
        for c in CASES:
            jobs = []
            for key, m, p, r, body in obj[c]:
                if m not in models or body.get('model') != m or body.get('reasoning_effort') != 'none':
                    raise Abort('pack')
                card = json.loads(body['messages'][1]['content'])
                if not isinstance(card.get('options'), list) or not card['options']:
                    raise Abort('pack')
                jobs.append((dict(key=key, card=card, body=body), m, p, r))
            if len(jobs) != exp['sizes'][c]:
                raise Abort('pack')
            if frozen_signature(c, exp['slot'], url, jobs) != exp['sigs'][c]:
                raise Abort('signature')
            out[c] = jobs
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        raise Abort('pack')
    return out


def file_bytes(db, path):
    """The committed ledger, read from its file (no dependence on SQLite's serialize API)."""
    db.commit()
    with open(path, 'rb') as f:
        return f.read()


def ledgers_from(text, exp, scratch):
    if exp['state_parts'] == 0:
        if text:
            raise Abort('state')
        return {}
    obj = unpack(text, exp['state_sha'], 'state')
    try:
        if sorted(obj) != sorted(exp['state_cases']):
            raise Abort('state')
        out = {}
        for c, b in obj.items():
            raw = base64.b64decode(b, validate=True)
            path = os.path.join(scratch, f'state-{c}.sqlite')
            with open(path, 'xb') as f:
                f.write(raw)
            db = sqlite3.connect(path)
            try:
                if db.execute('select sig,identity from config').fetchall() != [(exp['sigs'][c], exp['owner'])]:
                    raise Abort('state')
                db.execute('select seq,rid,item,model,p,r,status,answer,at,detail from events limit 1').fetchall()
                db.execute('select lock,machine,at,approval from releases limit 1').fetchall()
                if file_bytes(db, path) != raw:
                    raise Abort('state')
            finally:
                db.close()
            out[c] = raw
    except (ValueError, TypeError, OSError, sqlite3.Error):
        raise Abort('state')
    return out


def selftest(scratch):
    """The ledger round trip used for every checkpoint must work here before any network step."""
    path = os.path.join(scratch, 'selftest.sqlite')
    db = sqlite3.connect(path)
    try:
        db.execute('create table t(x)')
        db.execute("insert into t values('v08d')")
        db.commit()
        raw = file_bytes(db, path)
    finally:
        db.close()
    if not raw.startswith(b'SQLite format 3\x00'):
        raise Abort('env')


def prepare():
    exp = expected()
    key, pack, state = environment(exp)
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import plan
    if os.path.dirname(os.path.abspath(plan.__file__)) != HERE:
        raise Abort('source')
    if plan.url != exp['url']:
        raise Abort('signature')
    jobs = jobs_from(pack, exp, plan.url, plan.models)
    scratch = tempfile.mkdtemp(prefix='v08d-')
    try:
        states = ledgers_from(state, exp, scratch)
        selftest(scratch)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    mac = hmac.new(bytes.fromhex(exp['nonce']), key.encode(), 'sha256').hexdigest()
    if not hmac.compare_digest(mac, exp['check']):
        raise Abort('binding')
    return exp, jobs, states, key


def seal(raw, exp):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    eph = X25519PrivateKey.generate()
    epub = eph.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    shared = eph.exchange(X25519PublicKey.from_public_bytes(bytes.fromhex(exp['receipt_pub'])))
    info = canonical(['v08d-receipt', exp['slot'], exp['pass'], exp['nonce']])
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=epub, info=info).derive(shared)
    nonce = os.urandom(12)
    return MAGIC + epub + nonce + AESGCM(key).encrypt(nonce, raw, info)


def write_sealed(out, exp, ledgers, outcome, final):
    bundle = canonical({'version': 'v08d', 'slot': exp['slot'], 'pass': exp['pass'], 'final': final, 'at': time.time(),
                        'outcome': outcome, 'ledgers': {c: base64.b64encode(b).decode() for c, b in ledgers.items()}})
    blob = seal(zlib.compress(bundle, 6), exp)
    tmp = out + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(blob)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, out)


def run(call=None, out='trial.enc', work='ledgers'):
    exp, jobs, states, key = prepare()
    import runner
    if os.path.dirname(os.path.abspath(runner.__file__)) != HERE:
        raise Abort('source')
    if os.path.exists(work) or os.path.exists(out) or os.path.exists(out + '.tmp'):
        raise Abort('env')
    os.mkdir(work)
    send = call or runner.api
    finals, outcome, current = {}, {}, {}
    write_sealed(out, exp, dict(states), outcome, False)          # prove sealing works before any request

    def snapshot():
        led = dict(states)
        led.update(finals)
        for c, db in current.items():
            led[c] = file_bytes(db, os.path.join(work, c + '.sqlite'))
        return led

    def guarded(body, rid):
        # The pending event of this request is committed; seal it before the request leaves. Without a
        # checkpoint nothing is sent: the frozen runner then records a failed attempt and stops.
        try:
            write_sealed(out, exp, snapshot(), outcome, False)
        except Exception:
            outcome['checkpoint_failures'] = outcome.get('checkpoint_failures', 0) + 1
            raise CheckpointError('checkpoint failed; request not sent')
        return send(body, rid)

    end = 'complete'
    try:
        for s in exp['run']:
            c = s['case']
            path = os.path.join(work, c + '.sqlite')
            if c in states:
                with open(path, 'xb') as f:
                    f.write(states[c])
            db = sqlite3.connect(path)
            current[c] = db
            try:
                runner.setup(db, exp['sigs'][c], exp['owner'])
                db.execute('create table if not exists releases(lock,machine,at,approval)')
                db.execute('insert into releases values(?,?,?,?)', (exp['freeze'], exp['machine'], time.time(), s['approval']))
                db.commit()
                sent = runner.run(db, jobs[c], guarded, len(jobs[c]), 'trial', key, s['cap'],
                                  min(exp['expires'], exp['deadline']))
                outcome[c] = dict(result='complete', sent=sent)
            except RuntimeError as e:
                msg = str(e)
                if msg == 'approval expired':
                    outcome[c] = dict(result='paused', reason='deadline' if time.time() < exp['expires'] else 'expired')
                    end = 'paused'
                else:
                    outcome[c] = dict(result='stopped', message=msg[:200])
                    end = 'stopped'
            finally:
                finals[c] = file_bytes(db, path)
                db.close()
                del current[c]
            if end != 'complete':
                break
    except Exception as e:      # adapter fault: still sealed below, reported as a stop
        outcome['_fault'] = type(e).__name__
        end = 'stopped'
    try:
        write_sealed(out, exp, snapshot(), outcome, True)
    except Exception:
        raise Abort('seal')
    if end != 'complete':
        raise Abort(end)


def main(argv, call=None):
    try:
        if argv[1:] == ['verify']:
            prepare()
        elif argv[1:] == ['run']:
            run(call)
        else:
            return 2
    except Abort as e:
        return CODES[e.kind]
    except Exception:
        return CODES['other']
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
