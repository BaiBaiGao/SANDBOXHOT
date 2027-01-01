"""真正联网的三件事：连平台（Wire）、连校园网（Link）、看 enrich 是不是要用 VPN（Hub）。别的文件都不往外发东西。"""
import asyncio, calendar, collections, email.utils, http.client, json, os, re, select, socket, ssl, subprocess, threading, time
from concurrent.futures import ThreadPoolExecutor
from store import run

KEEP = ('x-request-id', 'x-cost', 'x-usage-cost', 'x-credits-used', 'x-ratelimit-limit-requests', 'x-ratelimit-remaining-requests', 'retry-after')


def why_text(e):
    return 'read timeout' if isinstance(e, TimeoutError) else type(e).__name__


def after(v):
    """Retry-After 可能是秒数，也可能是日期，统一换成还要等多少秒。"""
    if not v:
        return None
    try:
        return max(0., float(v))
    except ValueError:
        d = email.utils.parsedate(v)
        return max(0., calendar.timegm(d) - time.time()) if d else None


def dial(host, port, ctx, peer, timeout=15):
    """新建一条校验过证书的连接；对端不是校内地址就当没连上。"""
    c = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
    try:
        c.connect()
        if peer and not c.sock.getpeername()[0].startswith(peer):
            raise ConnectionError('不是校内地址')
        c.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, v in (('TCP_KEEPIDLE', 20), ('TCP_KEEPINTVL', 10), ('TCP_KEEPCNT', 4)):       # 隧道静默断开时一分钟左右就能发现
            if hasattr(socket, name):
                c.sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), v)
        return c
    except BaseException:
        c.close()
        raise


class Wire:
    """每个账户自己的长连接，一条连接同一时刻只跑一道题。"""
    IDLE = 2.5              # 闲置超过这么久就换新连接，免得正好撞上对方关闭

    def __init__(s, keys, host, port=443, peer=None, ctx=None, wait=300, total=340, tag='r19'):
        s.keys, s.host, s.port, s.peer, s.wait, s.total, s.tag = keys, host, port, peer, wait, total, tag
        s.ctx = ctx or ssl.create_default_context()
        s.free, s.live, s.lock, s.gen = collections.defaultdict(list), {}, threading.Lock(), 0
        s.pool, s.stops = ThreadPoolExecutor(40), set()

    def _take(s, i):
        """取一条还热着的连接。对方已经关掉的（读端有动静）不用。"""
        while True:
            with s.lock:
                if not s.free[i]:
                    return None
                c, t = s.free[i].pop()
            if time.monotonic() - t < s.IDLE and not select.select([c.sock], [], [], 0)[0]:
                return c
            c.close()

    def _call(s, i, data, rid, mark, gen):
        c = None
        try:
            c = s._take(i) or dial(s.host, s.port, s.ctx, s.peer)
            c.sock.settimeout(s.wait)
            with s.lock:
                if gen != s.gen:
                    raise ConnectionError('连接已收回')
                s.live[rid] = c
            mark(rid)                       # 从下一行往后，都要当作可能已经发出
        except Exception as e:
            with s.lock:
                s.live.pop(rid, None)
            if c:
                c.close()
            return dict(phase='unsent', why='没连上 ' + why_text(e))
        code, buf, h, keep = None, b'', {}, False
        try:
            c.request('POST', '/v1/chat/completions', data, {
                'Content-Type': 'application/json', 'Authorization': 'Bearer ' + s.keys[i], 'X-Request-ID': f'{s.tag}-{rid}'})
            r = c.getresponse()
            code, h = r.status, {k.lower(): v[:200] for k, v in r.getheaders() if k.lower() in KEEP}
            size = r.length                 # 标准库读到半截断线时会悄悄当成读完，所以自己核对长度
            if size is None:
                buf = r.read()
                if not r.chunked:
                    json.loads(buf)         # 既没写长度也没分块，只能靠内容判断有没有传完整
            while size and len(buf) < min(size, 1 << 20):
                x = r.fp.read1(min(65536, size - len(buf)))
                if not x:
                    raise ConnectionError('回答只收到一半')
                buf += x
            if size is not None and len(buf) != size:
                raise ConnectionError('回答长度超过接收上限')
            keep = not r.will_close and (size is None or len(buf) == size)
            r.close()
            return dict(phase='http', http=code, raw=s.clean(buf), hdr=h, after=after(h.get('retry-after')))
        except Exception as e:
            buf += getattr(e, 'partial', None) or b''
            return dict(phase='lost', why=why_text(e), http=code, raw=s.clean(buf) if buf else None)
        finally:
            with s.lock:
                s.live.pop(rid, None)
                keep = keep and gen == s.gen
                if keep:
                    s.free[i].append((c, time.monotonic()))
            if not keep:
                c.close()

    def clean(s, buf):
        t = buf.decode(errors='replace')
        for k in s.keys:
            if k:
                t = t.replace(k, '[redacted]')
        return t

    async def call(s, i, data, rid, mark):
        loop = asyncio.get_running_loop()
        started = []
        def tracked(x):
            started.append(True)  # 线程可能已清掉 live，但结果尚未送回事件循环
            mark(x)
        f, stop = loop.run_in_executor(s.pool, s._call, i, data, rid, tracked, s.gen), loop.create_future()
        s.stops.add(stop)
        try:
            await asyncio.wait([f, stop], timeout=s.total, return_when=asyncio.FIRST_COMPLETED)
        finally:
            s.stops.discard(stop)
        if not f.done():                    # 整体断开，或者对方一点一点吐字节拖过了总时限
            with s.lock:
                c = s.live.get(rid)
            s._cut(c)
            await asyncio.wait([f], timeout=2)
        if f.done():
            return f.result()
        with s.lock:                        # 还没登记到 live 的，后面一定会发现连接已收回，不会再发
            sent = bool(started) or rid in s.live or not stop.done()
        return dict(phase='lost' if sent else 'unsent', why='连接被收回' if stop.done() else '超过总时限')

    def _cut(s, c):
        try:
            c.sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass

    def reset(s):
        """断开 VPN 后收回全部连接，还在等的线程会立刻返回。"""
        with s.lock:
            s.gen += 1
            every = [*s.live.values(), *(c for q in s.free.values() for c, _ in q)]
            s.free.clear()
        for c in every:
            s._cut(c)
        for stop in s.stops:
            stop.done() or stop.set_result(1)


def models(host, port, ctx, peer, key, timeout=12):
    """免费的模型列表接口，只用来探路和验钥匙。返回（HTTP 状态，模型名单）；没连上返回（None, []）。"""
    try:
        c = dial(host, port, ctx, peer, timeout)
    except Exception:
        return None, []
    try:
        c.request('GET', '/v1/models', headers={'Authorization': 'Bearer ' + key})
        r = c.getresponse()
        raw = r.read(1 << 20)
        try:
            return r.status, [x['id'] for x in json.loads(raw)['data']]
        except Exception:
            return r.status, []
    except Exception:
        return None, []
    finally:
        c.close()


def vpn_kind(code, log):
    """登录失败分两种：网络不通可以很快再试；账号被拒要拉长间隔，免得把账号锁住。"""
    t = log.lower()
    if code == 2:
        return 'auth'
    if code == 3 and not re.search(r'timed out|refused|unreachable|reset by peer|resolve|ssl connection failure|failed to (connect|open)', t) \
            and re.search(r'login failed|authentication|password|input required|denied|invalid', t):
        return 'auth'
    return 'net'


def loose(cmd, cwd):
    """放到后台、和主程序脱钩的小进程。不给它任何钥匙。"""
    env = {k: v for k, v in os.environ.items() if k in ('PATH', 'HOME', 'LANG')}
    subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=os.name == 'posix')


def fine(code, names):
    """免费接口算不算正常。返回 200 却没有模型名单，多半是维护页面，不拿题目去试。"""
    return code is not None and code < 500 and not (code == 200 and not names)


class Link:
    """校园网。登录脚本原样沿用旧项目那份，这里只加分流、验钥匙和探路。"""

    def __init__(s, keys, good, host, env, here, peer='10.', port=443, ctx=None, beat=None, limit=200):
        s.beat, s.limit = beat, limit       # 心跳停这么久就由 guard.sh 断开；必须短于备用机接班的 300 秒
        s.keys, s.good, s.host, s.env, s.here, s.peer, s.port, s.ctx = keys, list(good), host, env, str(here), peer, port, ctx or ssl.create_default_context()

    def _models(s, i, timeout=12):
        return models(s.host, s.port, s.ctx, s.peer, s.keys[i], timeout)

    def _down(s):
        run(['bash', 'scripts/cloud_vpn.sh', 'down'], 60, s.env, s.here)
        run(['bash', 'split.sh', 'off'], 60, s.env, s.here)

    def _up(s):
        s._down()                           # 本机若还挂着上个进程留下的会话，先断干净，绝不叠两个
        code, log = run(['bash', 'scripts/cloud_vpn.sh', 'up'], 300, s.env, s.here)
        if code not in (0, 5):
            s._down()
            return dict(kind=vpn_kind(code, log), why=f'{code} ' + log[-300:])
        if s.beat:
            loose(['bash', 'guard.sh', str(s.beat), str(s.limit)], s.here)
        for n in range(3):                  # 刚登录时校园网的域名解析、GitHub 的连接偶尔慢半拍，隔几秒再试两次
            if getattr(s,'rotate',False):
                split=(1,'staged')
                break
            split = run(['bash', 'split.sh', 'on'], 90, s.env, s.here)
            if split[0] == 0:
                break
            try:                            # 超时的话看它卡在哪一步
                split = split[0], split[1] + ' ' + ' '.join(open('/tmp/r19-split.txt').read().split())
            except OSError:
                pass
            time.sleep(5)
        seen = {i: s._models(i) for i in s.good}
        if not any(fine(*x) for x in seen.values()):
            s._down()
            return dict(kind='api', why=str({i: c for i, (c, _) in seen.items()}))
        names = sorted({m for _, ms in seen.values() for m in ms})
        bad = [i for i in range(len(s.keys)) if i not in seen or seen[i][0] in (401, 403)]
        return dict(kind='ok', bad=bad, models=names, split=split[0] == 0, why=split[1][-200:])

    async def _do(s, f, *a):
        return await asyncio.get_running_loop().run_in_executor(None, f, *a)

    async def up(s):
        return await s._do(s._up)

    async def down(s):
        await s._do(s._down)

    async def probe(s):
        """隧道和平台还通不通。只问免费接口，不花钱。几把钥匙一起问，有一把问得通就算通：一个账户的毛病不能当成隧道断了。"""
        return any(fine(*x) for x in await asyncio.gather(*[s._do(s._models, i, 10) for i in s.good]))

    async def key_ok(s, i):
        if i not in s.good:
            return False
        code, _ = await s._do(s._models, i)
        return True if code == 200 else False if code in (401, 403) else None


class Hub:
    """enrich 也用同一个 VPN 账号。它一排队或开跑，我们就让出来；它结束了再接着跑。不碰它的任何设置。"""

    def __init__(s, repo, token, flow='enrich.yml', fresh=900, api='https://api.github.com'):
        s.url, s.fresh = f'{api}/repos/{repo}/actions/workflows/{flow}/runs?per_page=10', fresh
        s.head = {'Accept': 'application/vnd.github+json', 'User-Agent': 'r19'}
        if token:
            s.head['Authorization'] = 'Bearer ' + token
        s.tag, s.rows = None, []

    def _get(s):
        import urllib.error, urllib.request
        h = dict(s.head, **({'If-None-Match': s.tag} if s.tag else {}))
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(urllib.request.Request(s.url, headers=h), timeout=15) as r:
                s.tag, s.rows = r.headers.get('ETag'), json.loads(r.read())['workflow_runs']
        except urllib.error.HTTPError as e:
            if e.code != 304:
                raise
        return s.rows

    def judge(s, rows, now):
        for r in rows:
            age = now - calendar.timegm(time.strptime(r['created_at'], '%Y-%m-%dT%H:%M:%SZ'))
            if r['status'] == 'in_progress' or (r['status'] != 'completed' and age < s.fresh):
                return True
        return False

    async def busy(s):
        return s.judge(await asyncio.get_running_loop().run_in_executor(None, s._get), time.time())
