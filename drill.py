"""免费演练用的东西：编出来的假题、本机假平台、故意捣乱。不含任何研究内容，也不调用真模型。
正式运行（mode=live）不会用到这个文件。"""
import asyncio, json, os, signal, ssl, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
from contract import digest
from outside import models
from seal import sha

MODELS = ['DeepSeek-V4.1-Flash', 'Qwen4-35B-A3B', 'Qwen3.8-27B', 'MiMo-V2.6-Pro', 'GLM-5.3', 'Kimi-K3.1-Pro']
# 题面里的暗号决定假平台怎么捣乱。twice 表示第一次坏、第二次好
SPICE = ['#raw502', '#busy', '#limit', '#hang', '#cut', '#long', '#think', '#junk', '#empty', '#drip', '#wrong']


def fake_plan(n, spice=0, chains=20):
    """n 道假题，其中一部分是要看前一步回答的续问。"""
    rows, need = [], {}

    def add(cid, m, arm, text):
        cfg = [cid, m, 0, 0, 0, 0, .2, 0, arm]
        rows.append(dict(id=digest(cfg), stage='drill', cfg=cfg, decode={'A': 'go', 'B': 'postpone'}, slot=int(digest(cid)[:6], 16) % 4, parent=None,
                         body=dict(model=MODELS[m], temperature=.2, max_tokens=16, reasoning_effort='none', messages=[
                             dict(role='system', content='这是自动化演练用的假题。'), dict(role='user', content=f'第 {cid} 题，{text}请只回答 A 或 B。')])))
        return len(rows) - 1
    for c in range(chains):
        up = add(f'T-{c}-0', c % 2, 'M0', '')
        for step in range(1, 4):
            k = add(f'T-{c}-{step}', c % 2, 'M2', '')
            rows[k]['parent'] = f'T-{c}-{step - 1}'
            need[k] = [up, 'postpone']
            up = k
    for i in range(n - len(rows)):
        mark = SPICE[i % len(SPICE)] + ' ' if i < spice else ''
        add(f'Q-{i}', i % 2 if i % 40 else 2 + i // 40 % 4, 'X', mark)
    return rows, need


class Site(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(s, addr, keys, delay, log=None, tls=None):
        super().__init__(addr, Desk)
        s.keys, s.delay, s.log, s.n, s.lock = keys, delay, log, {}, threading.Lock()
        s.live, s.peak, s.conns = 0, 0, 0
        if tls:
            s.socket = tls.wrap_socket(s.socket, server_side=True, do_handshake_on_connect=False)

    def note(s, **x):
        if s.log:
            with s.lock, open(s.log, 'a', encoding='utf8') as f:
                f.write(json.dumps(x, ensure_ascii=False) + '\n')

    def handle_error(s, *a):
        pass


class Desk(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    timeout = 600

    def setup(s):
        super().setup()
        s.server.conns += 1

    def log_message(s, *a):
        pass

    def reply(s, code, raw, head=(), size=None):
        raw = raw.encode()
        s.send_response(code)
        s.send_header('Content-Length', str(size or len(raw)))
        for k, v in head:
            s.send_header(k, v)
        s.end_headers()
        s.wfile.write(raw)
        s.wfile.flush()

    def who(s):
        k = (s.headers.get('Authorization') or '')[7:]
        h = sha(k.encode())[:16]
        return s.server.keys.index(h) if h in s.server.keys else None

    def do_GET(s):
        i = s.who()
        if i is None:
            return s.reply(401, '{"error":{"message":"invalid key"}}')
        s.reply(200, json.dumps(dict(object='list', data=[dict(id=m) for m in MODELS])))

    def do_POST(s):
        v, t = s.server, time.time()
        data = s.rfile.read(int(s.headers['Content-Length']))
        i, rid, b = s.who(), s.headers.get('X-Request-ID'), json.loads(data)
        q = b['messages'][-1]['content']
        h = sha(data)
        with v.lock:
            v.n[h] = n = v.n.get(h, 0) + 1
            v.live += 1
            v.peak = max(v.peak, v.live)
        out = 'ok'
        try:
            if i is None:
                out = '401'
                return s.reply(401, '{"error":{"message":"invalid key"}}')
            time.sleep(v.delay[0] + (v.delay[1] - v.delay[0]) * int(h[:6], 16) / 16 ** 6)
            busy = '{"error":{"code":500,"message":"服务当前繁忙，请稍后重试","type":"server_error"}}'
            text, stop, extra, use = 'AB'[int(h[6:12], 16) % 5 > 1], 'stop', {}, 2
            mark = next((x for x in SPICE if x in q), None)
            if mark and n == 1 or mark in ('#raw502', '#hang', '#cut', '#drip'):
                out = mark or 'ok'
                if mark == '#raw502':
                    return s.reply(502, '<html>Bad Gateway</html>')
                if mark == '#busy':
                    return s.reply(502, busy)
                if mark == '#limit':
                    return s.reply(429, '{"error":{"message":"rate limit"}}', [('Retry-After', '3')])
                if mark == '#hang':
                    time.sleep(500)
                    return
                if mark == '#junk':
                    return s.reply(200, '<html>系统维护中</html>')
                if mark == '#long':
                    text, stop, use = 'A，因为', 'length', 16
                if mark == '#think':
                    extra = dict(reasoning_content='想一想')
                if mark == '#empty':
                    text = ''
                if mark == '#wrong':
                    text = 'Z'
            raw = json.dumps(dict(id=f'{h[:12]}-{n}-{rid}', object='chat.completion', created=int(t), model=b['model'],
                                  choices=[dict(index=0, finish_reason=stop, message=dict(role='assistant', content=text, **extra))],
                                  usage=dict(prompt_tokens=len(q), completion_tokens=use, total_tokens=len(q) + use)), ensure_ascii=False)
            if out == '#cut':
                s.reply(200, raw[:40], size=len(raw.encode()))
                s.connection.close()
                return
            if out == '#drip':
                s.send_response(200)
                s.send_header('Content-Length', str(len(raw.encode())))
                s.end_headers()
                for x in raw.encode():
                    s.wfile.write(bytes([x]))
                    s.wfile.flush()
                    time.sleep(3)
                return
            s.reply(200, raw)
        except (OSError, ValueError):
            out += ' 对方已断开'
        finally:
            with v.lock:
                v.live -= 1
            v.note(t=round(t, 3), rid=rid, slot=i, sha=h, n=n, out=out)


def cert(folder):
    """现场生成一张只给 127.0.0.1 用的自签证书，用完就丢。"""
    import datetime, ipaddress
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key, now = ec.generate_private_key(ec.SECP256R1()), datetime.datetime.now(datetime.timezone.utc)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, 'r16 drill')])
    c = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now - datetime.timedelta(hours=1)).not_valid_after(now + datetime.timedelta(days=3))
         .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), False)
         .add_extension(x509.BasicConstraints(ca=True, path_length=None), True).sign(key, hashes.SHA256()))
    folder.mkdir(parents=True, exist_ok=True)
    pem = c.public_bytes(serialization.Encoding.PEM)
    k = folder / 'fake.key'
    k.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (folder / 'fake.pem').write_bytes(pem)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(folder / 'fake.pem', k)
    return tls, pem


def serve(folder, port, keys, delay, log=True):
    tls, pem = cert(folder)
    site = Site(('127.0.0.1', port), keys, delay, folder / 'server.jsonl' if log else None, tls)
    (folder / 'ca.pem').write_bytes(pem)            # 最后写，表示已经可以连
    return site


class DeskLink:
    """本机离线测试的假 VPN：有 vpn_down 这个文件就当登录不上。"""

    def __init__(s, keys, good, host, port, ctx):
        s.keys, s.good, s.a, s.flag = keys, list(good), (host, port, ctx, None), Path(os.getenv('RUNNER_TEMP') or '.') / 'r16/vpn_down'

    async def _models(s, i):
        return await asyncio.get_running_loop().run_in_executor(None, lambda: models(*s.a, s.keys[i], 5))

    async def up(s):
        if s.flag.exists():
            return dict(kind='net', why='演练：登录不上')
        seen = {i: await s._models(i) for i in s.good}
        if all(c is None for c, _ in seen.values()):
            return dict(kind='api', why='假平台没起来')
        return dict(kind='ok', split=True, models=MODELS, bad=[i for i in range(len(s.keys)) if i not in seen or seen[i][0] == 401])

    async def down(s):
        pass

    async def probe(s):
        return (await s._models(s.good[0]))[0] == 200

    async def key_ok(s, i):
        c = (await s._models(i))[0] if i in s.good else 401
        return True if c == 200 else False if c == 401 else None


class DeskHub:
    async def busy(s):
        return (Path(os.getenv('RUNNER_TEMP') or '.') / 'r16/enrich').exists()


def played(b):
    """账本里真演成了的捣乱：[那条记录, 什么时候缓过来的]。没缓过来就是 None。
    崩溃、失联、卡死要看到没交班就换了一任；断隧道要看到因为不通而断开。记了却没演成的不算，由下一任补演。"""
    # 逐页重放时上一任的补记页排在其原任期末，时间排序却可能把交班放在新任之后。
    # 该页已记交班，证明预告不足以证明真的卡死。实际触发另核对 GitHub 作业日志。
    cancelled, ended = set(), False
    for row in reversed(b.notes):
        if row[0] == 'lease':
            ended = False
        elif row[0] == '交班':
            ended = True
        elif ended and row[0].startswith('演练：故意') and row[0] != '演练：故意断隧道':
            cancelled.add(id(row))
    ns, out = sorted((n for n in b.notes if len(n) > 2 and id(n) not in cancelled), key=lambda n: n[2]), []
    for j, n in enumerate(ns):
        if not n[0].startswith('演练：故意'):
            continue
        after = ns[j + 1:]
        if n[0][5:] == '断隧道':
            cut = next((m[2] for m in after if m[0] == '断开' and m[1][0] == '隧道不通' and m[2] - n[2] < 300), None)
            if cut:
                out.append([n, next((m[2] for m in after if m[0] == '连上' and m[2] > cut), None)])
        else:
            m = next((m for m in after if m[0] in ('交班', 'lease')), None)
            if m is None or m[0] == 'lease':
                out.append([n, m and m[2]])
    return out


def pick(e, hits):
    """这一任该演哪一种捣乱：账本里还没演过的第一种。哪一任太短没演成，就由下一任补上。"""
    done = {n[0] for n, _ in played(e.book)}
    return next((x for x in hits if '演练：故意' + x[0] not in done), None)


async def sabotage(e, hits, folder):
    """捣乱：开工多少秒以后、怎么坏。"""
    x = pick(e, hits)
    if not x:
        return
    kind, sec = x
    while not e.rate:
        await asyncio.sleep(1)
    await asyncio.sleep(sec)
    e.note('演练：故意' + kind)
    t = e.now()
    while e.store.fresh < t or not e.busy():        # 等这条记录存进了云端、手里又正有题在途，再下手：事后好对账
        if e.halt:
            return
        await asyncio.sleep(.2)
    if kind == '崩溃':
        os._exit(9)
    if kind == '失联':
        (folder / 'lost').write_text('1')
        os._exit(9)
    if kind == '全卡死' and os.name == 'posix':      # 连看着它的父进程也不动：只能靠 guard.sh 断开校园网，再由另一台接班
        os.kill(os.getppid(), signal.SIGSTOP)
    if kind in ('卡死', '全卡死'):
        time.sleep(3600)
    if kind == '断隧道' and os.name == 'posix':       # 把发往隧道和假平台的包静悄悄丢掉，看它能不能自己发现、断开、重连
        cut = lambda how: [subprocess.run(['sudo', '-n', 'iptables', how, 'OUTPUT', '-o', *x, '-j', 'DROP'], stdin=subprocess.DEVNULL, capture_output=True)
                           for x in (['tun0'], ['lo', '-p', 'tcp', '--dport', str(e.cfg['chat'][1])])]
        cut('-I')
        await asyncio.sleep(75)
        cut('-D')


def exam(p, b, cfg):
    """给演练自动打分，不用人去读日志。每一项都从账本里找证据。返回（过/没过/注意，项目，说明）。"""
    mark = lambda ok: '过' if ok else '没过'
    out, on = [], [n for n in b.notes if n[0] == '连上']
    if cfg['mode'] == 'drill':
        pre = next((n[1] for n in b.notes if n[0] == '预检'), {})
        turns = any(n[0] == '改为轮流' for n in b.notes)
        late, met = next((n[1] for n in b.notes if n[0] == '上一台超时以后'), None), pre.get('VPN') == 'ok'
        bad, gone = pre.get('被拒的账户') or [], pre.get('平台没列出的模型') or []
        warn = lambda ok: '过' if met and ok else '注意'
        out += [(mark(pre.get('存档可写可读')), '存进状态分支的回执能读回来', ''), (mark(pre.get('能看到enrich')), '看得到 enrich 在不在跑', ''),
                (mark(on), '校园网登得上', f'{len(on)} 次'), ('注意' if turns else mark(on), '连着校园网时也能存档', '分流没成功，已自动改成轮流，会慢一些，不影响跑完' if turns else ''),
                (mark(late in ('cancelled', 'failure')), '一台机器超时以后，排在它后面的照常开工', late or '没有开工'),
                (warn(not bad), '四个账户的钥匙平台都认', '不认的槽：' + '、'.join(map(str, bad)) if bad else '' if met else '预检那会儿校园网没连上，没验成'),
                (warn(not gone), '六个模型都在平台名单里', '、'.join(gone) if gone else '' if met else '预检那会儿校园网没连上，没验成')]
    done = sorted(x.t0 for x in b.at.values() if x.code == 'D')
    hit = played(b)
    for n, up in hit:
        back = next((round((t - n[2]) / 60, 1) for t in done if up and t > up), None)
        out.append((mark(back is not None), n[0][3:] + '以后又有回答', f'{back} 分钟' if back is not None else ''))
    lack = {x[0] for x in cfg.get('hits', ())} - {n[0][5:] for n, _ in hit}
    out.append((mark(not lack), '每种捣乱都演到了', '、'.join(sorted(lack))))
    out.append((mark(b.closed and b.closed[0] == 'done'), '全部题都有归宿', b.closed[0] if b.closed else '还没收尾'))
    many = sum(sum(b.at[r].code == 'D' for r in rs) > 1 for rs in b.tries.values())
    out.append((mark(not many), '没有一道题收了两份回答', many or ''))
    return out


def verdict(p, b, cfg):
    bad = [x[1] for x in exam(p, b, cfg) if x[0] == '没过']
    return '没通过：' + '、'.join(bad) if bad else '通过'


def dummy_keys():
    return [f'drill-only-slot-{i}' for i in range(4)]


if __name__ == '__main__':
    folder = Path(sys.argv[1])
    man = json.loads((HERE / 'manifest.json').read_bytes())['drill']
    keys = [sha(k.encode())[:16] for k in dummy_keys()] if not man.get('desk') else [sha((os.getenv(f'K{i}') or '').encode())[:16] for i in range(4)]
    serve(folder, man['port'], keys, man['delay']).serve_forever()
