"""v08c cloud adapter: one synthetic probe slot, the eight frozen v08 pilot jobs, one pass.

- runner.py next to this file is a byte-identical copy of the frozen v08 runner (digest-checked);
  plan.py is a stub without prompts. No retries, no account fallback, no second pass.
- Before the VPN step ("verify") and again before sending ("run"), the sources, the pack digest,
  the frozen signature for this slot, the run attempt and the key binding (HMAC with a committed
  nonce) are checked. A key that is not the bound holder's key stops the job before any request.
- The SQLite ledger is sealed to a local X25519 public key: no symmetric key lives in the cloud.
- Nothing is printed. The workflow discards output; only the exit code is visible.
"""
import base64, hashlib, hmac, json, os, sqlite3, sys

HERE = os.path.dirname(os.path.abspath(__file__))
MAGIC = b'V08C1'
CODES = {'source': 10, 'pack': 11, 'signature': 12, 'binding': 13, 'attempt': 14,
         'env': 15, 'stopped': 20, 'seal': 30, 'other': 40}


class Abort(Exception):
    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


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
        if sorted(exp['sources']) != ['cloud_probe.py', 'plan.py', 'runner.py']:
            raise Abort('source')
        for name, want in sorted(exp['sources'].items()):
            if sha(read(name)) != want:
                raise Abort('source')
        if type(exp['slot']) is not int or not exp['owner'] or not exp['sig'] or type(exp['expires']) not in (int, float):
            raise Abort('source')
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise Abort('source')
    return exp


def frozen_signature(slot, url, jobs):
    """Same construction as v08 plan.signature('pilot', 'probe', slot, jobs)."""
    h = hashlib.sha256(canonical(['v08', 'pilot', 'probe', slot, url]))
    for t, m, p, r in jobs:
        h.update(canonical([t['key'], r, p, t['body']]))
    return h.hexdigest()


def jobs_from(pack, exp):
    if sha(pack) != exp['pack_sha']:
        raise Abort('pack')
    jobs = []
    try:
        for key, m, p, r, body in json.loads(pack):
            if body.get('model') != m or body.get('reasoning_effort') != 'none':
                raise Abort('pack')
            jobs.append((dict(key=key, card=json.loads(body['messages'][1]['content']), body=body), m, p, r))
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        raise Abort('pack')
    if len(jobs) != 8:
        raise Abort('pack')
    return jobs


def environment():
    if os.environ.get('GITHUB_RUN_ATTEMPT') != '1':
        raise Abort('attempt')
    key = os.environ.get('TONGJI_API_KEY', '')
    try:
        pack = base64.b64decode(os.environ.get('METRO_PACK', ''), validate=True)
    except ValueError:
        raise Abort('env')
    if len(key) < 12 or not pack:
        raise Abort('env')
    return key, pack


def prepare():
    exp = expected()
    key, pack = environment()
    jobs = jobs_from(pack, exp)
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import plan
    if os.path.dirname(os.path.abspath(plan.__file__)) != HERE:
        raise Abort('source')
    if plan.url != exp['url'] or frozen_signature(exp['slot'], plan.url, jobs) != exp['sig']:
        raise Abort('signature')
    mac = hmac.new(bytes.fromhex(exp['nonce']), key.encode(), 'sha256').hexdigest()
    if not hmac.compare_digest(mac, exp['check']):
        raise Abort('binding')
    return exp, jobs, key


def seal(raw, exp):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    eph = X25519PrivateKey.generate()
    epub = eph.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    shared = eph.exchange(X25519PublicKey.from_public_bytes(bytes.fromhex(exp['receipt_pub'])))
    info = canonical(['v08c-receipt', exp['slot'], exp['sig']])
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=epub, info=info).derive(shared)
    nonce = os.urandom(12)
    return MAGIC + epub + nonce + AESGCM(key).encrypt(nonce, raw, info)


def run(call=None, out='probe.enc', ledger='pilot.sqlite'):
    exp, jobs, key = prepare()
    import runner
    if os.path.dirname(os.path.abspath(runner.__file__)) != HERE:
        raise Abort('source')
    if os.path.exists(ledger) or os.path.exists(out):
        raise Abort('env')
    stopped = None
    db = sqlite3.connect(ledger)
    try:
        runner.setup(db, exp['sig'], exp['owner'])
        runner.run(db, jobs, call or runner.api, 8, 'pilot', key, 8, exp['expires'])
    except Exception as e:  # every stop is sealed and reported, never retried
        stopped = e
    finally:
        db.close()
    try:
        with open(ledger, 'rb') as f:
            blob = seal(f.read(), exp)
        with open(out, 'xb') as f:
            f.write(blob)
        os.remove(ledger)
    except Exception:
        raise Abort('seal')
    if stopped is not None:
        raise Abort('stopped')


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
