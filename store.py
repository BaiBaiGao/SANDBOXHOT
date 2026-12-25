"""云端存档。状态分支只追加加密批次；靠“非强制推送”保证同一时刻只有一个写入者。

lease.json 是写入权：epoch 每换一次手加一。旧机器再推送时会发现头部动过、epoch 变大，
立即停发，只许补交自己登记过的回执。
"""
import asyncio, base64, concurrent.futures, json, os, signal, subprocess
from pathlib import Path
from seal import box, unbox


class Down(Exception):
    """暂时连不上，或者不知道对方收没收到。可以原样再试。"""


class Fenced(Exception):
    """写入权已经被别的机器接管。"""


class Broken(Exception):
    """账本解不开或对不上。必须停止付费。"""


def own(name):
    """正页，也就是有写入权的人写的批次。L 开头的是旧机器事后补交的回执，另外编号。"""
    return name[:4] == 'log/' and name[9] != 'L'


def gaps(names, lease, least=0):
    """账本一页都不能少：任期从 1 连着数，每一任的页码从 0 连着数，总页数和 lease.json 写的一样。返回毛病，齐全就返回空。
    少了一页，那页上发过的题会被当成没发过，再发就是重复收费，所以宁可停。"""
    have = sorted((int(n[4:8]), int(n[9:15])) for n in names if own(n))
    want, at = (lease or {}).get('pages', 0), (0, 0)
    for e, q in have:
        if (e, q) not in ((at[0], at[1] + 1), (at[0] + 1, 0)):
            return f'第 {at[0]} 任第 {at[1]} 页后面缺页'
        at = e, q
    if len(have) != want:
        return f'应有 {want} 页，只看到 {len(have)} 页'
    return f'先前已经有 {least} 页，现在只剩 {want} 页' if want < least else ''


class Batch:
    def __init__(b, events, late):
        b.events, b.late = events, late
        b.first = None          # 第一次尝试推送的时刻


class Store:
    GAP = 90        # 两次成功查看间隔超过这么久，中间那段不算“对方没动静”

    def __init__(s, remote, key, tag, owner, now, ttl=300, floor=0):
        """floor: 前面的作业亲眼见过多少页。现在看到的比它少，说明账本被删过或被退回了旧版。"""
        s.remote, s.key, s.tag, s.owner, s.now, s.ttl, s.floor = remote, key, tag, owner, now, ttl, floor
        s.done = set()          # 读过或写过的批次名
        s.head = s.lease = s.epoch = None
        s.base = None           # 已经读透的那一版。只许接在它后面写：最新版拉下来了、还没读完就写，会把别人刚拿走的写入权改回来
        s.short, s.loose, s.lack = None, False, []  # 从什么时候起看到账本不齐；loose 只给最后的汇总用：读得出多少算多少
        s.fresh = -1e18         # 最近一次“确认存进云端”的那次推送是什么时候开始的
        s.term = ttl            # 那次写进云端的有效期：这么久没有下一次，别的机器就会接班
        s.quiet = 0.            # 亲眼看到头部不动的累计秒数
        s.last = None
        s.box = []              # 读到但还没交给账本的事件

    # ---- 读
    def news(s):
        """取走新读到的事件。重复记账没有副作用，所以自己写的批次读回来也不用特判。"""
        out, s.box = s.box, []
        return out

    async def refresh(s):
        """拉最新，把没读过的批次按名字顺序放进 box。中途失败就当没读，下次重来。返回新批次 {名字: 事件}。"""
        head = await s.remote.sync()
        t = s.now()
        if head != s.head:
            s.quiet = 0.
        elif s.last is not None and t - s.last <= s.GAP:
            s.quiet += t - s.last
        s.last = t
        if head and head == s.head:
            s.base = head
            return {}
        names = await s.remote.names() if head else []
        raw = await s.remote.read('lease.json') if head else None
        lease = json.loads(raw) if raw else None
        lack = gaps(names, lease, s.known())
        if lack and s.loose:
            s.lack.append(lack)
        elif lack:                      # 也许只是 GitHub 各处还没同步好：先当作连不上，隔一会儿再看；过了一分钟还这样才认定坏了
            s.short = t if s.short is None else s.short
            raise (Broken if t - s.short >= s.ttl / 5 else Down)('账本不齐：' + lack)
        s.short, s.lease, out = None, lease, {}
        for name in sorted(names):
            if name.startswith('log/') and name not in s.done:
                out[name] = s.open(name, await s.remote.read(name))
        s.done.update(out)
        for ev in out.values():
            s.box.extend(ev)
        s.head = s.base = head
        return out

    def open(s, name, raw):
        try:
            return unbox(s.key, f'{s.tag}/{name}', raw)
        except Exception as e:
            if s.loose:
                s.lack.append(name + ' 解不开')
                return []
            raise Broken(f'{name} 解不开 {type(e).__name__}')

    def pages(s):
        return sum(map(own, s.done))

    def known(s):
        """自己读到的和前面的班说过的，取多的那个。交给下一班的也是它：自己一页没读到时，绝不能传个 0 下去。"""
        return max(s.floor, s.pages())

    def expired(s):
        """自己也连不上云端的时间不算对方失联，避免 GitHub 故障时互相抢。"""
        return s.lease is None or not s.lease['open'] or s.quiet >= s.lease['ttl']

    # ---- 写入权
    async def held(s):
        """现在就去云端看一眼，写入权还在不在自己手里。"""
        await s.refresh()
        return bool(s.lease) and s.lease['epoch'] == s.epoch

    def _lease(s, epoch, is_open=True, ttl=None):
        return json.dumps(dict(epoch=epoch, owner=s.owner, open=is_open, ttl=ttl or s.ttl, beat=int(s.now()), pages=s.pages() + 1)).encode()

    async def take(s):
        """拿写入权。别人先拿到就返回 False。"""
        if s.lease and s.lease['open'] and s.lease['owner'] == s.owner and s.lease['epoch'] != s.epoch:
            s.epoch, s.fresh, s.term = s.lease['epoch'], s.lease['beat'], s.lease['ttl']        # 上次其实抢到了，只是没收到确认
            return True
        epoch = max([s.lease['epoch'] if s.lease else 0, *(int(n[4:8]) for n in s.done if own(n))]) + 1       # 接着账本里出现过的最大一任往下排
        name, t = f'log/{epoch:04d}/000000.bin', s.now()
        ev = [['N', 'lease', s.owner, t]]
        raw = s._lease(epoch)
        files = {name: box(s.key, f'{s.tag}/{name}', ev), 'lease.json': raw}
        new = await s.remote.push(files, s.base)        # 结果不明会抛 Down，下一轮先看是不是已经落在自己名下
        if not new:
            await s.refresh()
            return False
        s.base = new
        s.done.add(name)
        s.epoch, s.fresh, s.term, s.lease = epoch, t, s.ttl, json.loads(raw)
        return True

    # ---- 写
    def pack(s, events, late=False):
        """内容一旦打包就不再改动，推送结果不明时只会原样重推。"""
        return s.bind(Batch(events, late))

    def bind(s, b):
        """页码接着已经存成的往下排，没存成的不占号，所以账本永远一页接一页。"""
        pre = f'log/{s.epoch:04d}/' + 'L' * b.late
        n = sum(x.startswith(pre) and own(x) != b.late for x in s.done)
        b.name = f'{pre}{n:06d}.bin'
        b.blob = box(s.key, f'{s.tag}/{b.name}', b.events)
        return b

    def mine(s, b):
        if not b.late and (s.lease or {}).get('epoch') != s.epoch:
            raise Fenced(str(s.lease))

    async def commit(s, b, is_open=True, ttl=None, extra=None):
        """推上去并确认。暂时失败抛 Down，被接管抛 Fenced。期间发现别人写的批次会进 box。"""
        while True:
            if s.short is not None:     # 刚才看到账本不齐：没恢复以前，一个字也不往上写
                await s.refresh()
            s.mine(b)
            t = s.now()
            b.first = t if b.first is None else b.first
            files = {b.name: b.blob, **(extra or {})}
            if not b.late:
                files['lease.json'] = s._lease(s.epoch, is_open, ttl)
            new = await s.remote.push(files, s.base)
            if new:
                s.base = new
                break
            await s.refresh()
            s.mine(b)                   # 先看换没换人，再看这一批存没存成：换了人还接着写，就把写入权改回自己了
            there = await s.remote.read(b.name)
            if there == b.blob:         # 上次其实推成功了，只是没收到确认
                t = b.first             # 不知道是哪一次生效的，按最早那次算，宁可早停
                break
            if there is not None:       # 这一页被自己上一批占了（当时没等到确认，以为没成）：内容照旧，换到下一页
                s.bind(b)
        s.done.add(b.name)
        if not b.late:
            s.fresh, s.term = t, ttl or s.ttl


def bare_env(*drop):
    """子进程只拿到它用得着的东西：四把平台钥匙从不往下传，VPN 账号只传给登录脚本。"""
    return {k: v for k, v in os.environ.items() if k not in ('K0', 'K1', 'K2', 'K3', 'T') and not k.startswith(drop or ('TONGJI_',))}


def quiet_env(token=None, url='https://github.com/'):
    """所有 git 子进程都不许弹窗、不许问密码；令牌走环境变量，不出现在命令行里。"""
    e = dict(bare_env(), GIT_TERMINAL_PROMPT='0', GCM_INTERACTIVE='never', GIT_ASKPASS='true', SSH_ASKPASS='true',
             GIT_HTTP_LOW_SPEED_LIMIT='500', GIT_HTTP_LOW_SPEED_TIME='30', LC_ALL='C')
    if token:
        head = 'AUTHORIZATION: basic ' + base64.b64encode(('x-access-token:' + token).encode()).decode()
        e.update(GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0=f'http.{url}.extraheader', GIT_CONFIG_VALUE_0=head)
    return e


def run(cmd, timeout, env=None, cwd=None, data=None):
    """带超时的子进程，超时连同它的子进程一起结束。标准输入永远是空的。"""
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE if data else subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, env=env, cwd=cwd, start_new_session=os.name == 'posix')
    try:
        out, _ = p.communicate(data, timeout=timeout)
        return p.returncode, out.decode(errors='replace')
    except subprocess.TimeoutExpired:
        if os.name == 'posix':
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            p.kill()
        try:
            p.communicate(timeout=10)
        except Exception:
            pass
        return 124, 'timeout'


class GitRemote:
    def __init__(s, url, branch, path, env=None, timeout=60):
        s.url, s.ref, s.path, s.env, s.wait = url, 'refs/heads/' + branch, Path(path), env or quiet_env(), timeout
        s.head = None
        s.pool = concurrent.futures.ThreadPoolExecutor(1)

    async def _do(s, f, *a):
        return await asyncio.get_running_loop().run_in_executor(s.pool, f, *a)

    def git(s, *a, timeout=None, ok=True):
        code, out = run(['git', '-C', str(s.path), *a], timeout or s.wait, s.env)
        if ok and code:
            raise Down(f'git {a[0]} {code} {out[-200:]}')
        return out.strip() if ok else (code, out)

    def _setup(s):
        if (s.path / '.git').exists():
            return
        s.path.mkdir(parents=True, exist_ok=True)
        s.git('init', '-q', '-b', 'state')
        for k, v in [('user.name', 'github-actions[bot]'), ('user.email', '41898282+github-actions[bot]@users.noreply.github.com'), ('gc.auto', '0'),
                     ('core.autocrlf', 'false'), ('commit.gpgsign', 'false'), ('core.fsync', 'none')]:
            s.git('config', k, v)
        s.git('remote', 'add', 'origin', s.url)

    def _remote(s):
        out = s.git('ls-remote', 'origin', s.ref)
        return out.split()[0] if out else None

    def _sync(s):
        s._setup()
        top = s._remote()
        if s.head and not top:          # 分支刚才还在，现在没了：别动本机这一份，由上面决定怎么办
            return None
        if top != s.head:
            deep = [] if s.head else ['--depth=1']
            s.git('fetch', '-q', *deep, 'origin', s.ref, timeout=s.wait * 4)
            top = s.git('rev-parse', 'FETCH_HEAD')
            s.git('reset', '-q', '--hard', top)
        s.head = top
        return top

    def _undo(s, base):
        if base:
            s.git('reset', '-q', '--hard', base)
        else:
            s.git('update-ref', '-d', 'HEAD')
            s.git('rm', '-rfq', '--cached', '.', ok=False)

    def _push(s, files, base):
        """接在 base 那一版后面写。成了就返回新版本号；云端已经不是那一版就返回 False，什么也不写。"""
        s._setup()
        if base != s.head or base and any(n.startswith('log/') and (s.path / n).exists() for n in files):
            return False                # 上面还没读透最新版；或者这一页存过了，绝不覆盖
        for name, raw in files.items():
            f = s.path / name
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(raw)
        s.git('add', '--', *files)
        s.git('commit', '-q', '-m', 'r19')
        lineage = s.git('rev-list', '--parents', '-1', 'HEAD').split()
        mine = lineage[0]
        if lineage[1:] != ([base] if base else []):
            s._undo(base)
            raise Down('本机提交未直接接在核对过的版本之后')
        # 仅追加一个直接子提交。即使远端退回祖先版本或被删，也不能趁机重建。
        expected = '--force-with-lease=' + s.ref + ':' + (base or '')
        code, out = s.git('push', '-q', expected, 'origin', mine + ':' + s.ref, ok=False)
        if code == 0:
            s.head = mine
            return mine
        try:
            top = s._remote()           # 失败或超时：先查远端到底收到没有
        except Down:
            s._undo(base)
            raise
        if top == mine:
            s.head = mine
            return mine
        s._undo(base)
        if top == base:
            raise Down('push 没生效 ' + out[-200:])
        return False

    def _names(s):
        return [p.relative_to(s.path).as_posix() for p in (s.path / 'log').rglob('*.bin')] if s.head else []

    def _read(s, name):
        f = s.path / name
        return f.read_bytes() if s.head and f.exists() else None

    async def sync(s):
        return await s._do(s._sync)

    async def push(s, files, base):
        return await s._do(s._push, files, base)

    async def names(s):
        return await s._do(s._names)

    async def read(s, name):
        return await s._do(s._read, name)
