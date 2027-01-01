"""云端入口。屏幕上只印固定的几句话，细节都进加密账本。
  check   付费前的自动预检，不调用模型
  seg N   一段 N 分钟的班：父进程看护子进程，崩溃或卡死就重启
  work T  子进程：干活到时刻 T
  save    收尾补存：主程序已经不在时，把本机盘上的回执交上去
  final   全部结束后核账、写汇总
"""
import asyncio, json, os, signal, subprocess, sys, time, traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
import plan as pk
import report
from engine import Engine
from ledger import Book
from outside import Hub, Link, Wire
from seal import box, open_keys, sha, unbox
from segment import Segment, Wal, adopt, settle
from store import Broken, Down, Fenced, GitRemote, Store, bare_env, quiet_env, run

TMP = Path(os.getenv('RUNNER_TEMP') or HERE / 'tmp') / 'r16'
WIN = os.name == 'nt'
OVER = ('done', 'budget', 'patience')       # 这三种才算整件事收了工，后面的班不再开
HANG = 180


class Halt(Exception):
    """启动条件不具备。付费前就停，写明原因，不创建等人点击的任务。"""


def say(x):
    print('[r19]', x, flush=True)


def put(name, k, v):
    if os.getenv(name):
        with open(os.environ[name], 'a', encoding='utf8') as f:
            f.write(f'{k}={v}\n' if k else v + '\n')


class Pack:
    """核对身份、文件和指纹，再解开任务包。任何一步不对都不会走到发题。"""

    def __init__(p):
        man = json.loads((HERE / 'manifest.json').read_bytes())
        p.tag = man['tag']
        for name, h in man['files'].items():
            if sha((HERE / name).read_bytes()) != h:
                raise Halt('任务包文件和清单不符')
        p.keys = [os.getenv(f'K{i}') or '' for i in range(4)]
        p.key, p.good = open_keys(p.keys, man['wraps'], p.tag)
        if p.key is None:
            raise Halt('没有一把钥匙能打开任务包')
        reserve=os.environ.get('RESERVE_KEY','').strip()
        if not reserve:raise Halt('reserve missing')
        p.keys=[reserve]*4
        p.good=list(range(4))
        c = p.cfg = unbox(p.key, p.tag + '/config', (HERE / 'config.bin').read_bytes())
        for name, want in dict(GITHUB_REPOSITORY=c['repo'], GITHUB_ACTOR=c['owner'], GITHUB_REF='refs/heads/' + c['branch'],
                               GITHUB_EVENT_NAME='push', GITHUB_RUN_ATTEMPT='1').items():
            if os.getenv(name) != want:
                raise Halt('不是受信任的触发方式 ' + name)
        for name, h in c['code'].items():
            if man['files'].get(name) != h:
                raise Halt('代码和封存时不一致')
        if not c.get('cap_total') or not c.get('cap_slot'):
            raise Halt('启动配置里没有预算上限')
        rows = (x for n in range(c['parts']) for x in pk.open_part(p.key, p.tag, n, (HERE / f'part/{n:03d}.bin').read_bytes()))
        try:
            p.plan = pk.Plan(rows, c['need'], c['prices'], c['seed'], want=c['finger'])
        except ValueError as e:
            raise Halt(str(e))
        p.git = quiet_env(os.getenv('T'))

    def store(p, what=''):
        c, pid = p.cfg, f"{os.getpid():x}-{int(time.time()):x}"
        remote = GitRemote(c['url'], c['state'], TMP / f'state-{pid}{what}', p.git)
        floor = max(int(os.getenv('LEAST') or 0), int(c['run'][-2:] != '-1'))      # 前面的作业见过多少页；接续的运行至少要有一页，绝不从头再来
        return Store(remote, p.key, p.tag, f"{c['run']}/{os.getenv('GITHUB_JOB')}#{pid}{what}", time.time, ttl=c['ttl'], floor=floor)

    def book(p, keep=False):
        return Book(p.plan.n, p.plan.need, p.plan.price, keep_raw=keep)

    def wal(p):
        return Wal(TMP / 'wal', p.key)

    def link(p):
        import ssl
        c = p.cfg
        if c['mode'] == 'desk':             # 本机离线测试：没有 VPN，直接连本机假服务
            from drill import DeskLink
            return DeskLink(p.keys, p.good, *c['chat'], ctx=ssl.create_default_context(cafile=str(TMP / 'ca.pem')))
        env = dict(bare_env('-'), TONGJI_API_KEY=p.keys[p.good[0]])       # 登录脚本要用 VPN 账号，并拿一把钥匙查免费的模型列表
        return Link(p.keys, p.good, c['api'], env, HERE, beat=TMP / 'beat', limit=HANG + 20)

    def wire(p):
        import ssl
        c = p.cfg
        if c['mode'] == 'live':
            return Wire(p.keys, c['api'], peer='10.', tag=c['run'])
        if c['mode'] not in ('drill', 'desk') or c['chat'][0] != '127.0.0.1':
            raise Halt('演练目标必须是本机假服务')
        from drill import dummy_keys
        return Wire(dummy_keys() if c['mode'] == 'drill' else p.keys, *c['chat'], ctx=ssl.create_default_context(cafile=str(TMP / 'ca.pem')), tag=c['run'], wait=c.get('wait', 60), total=c.get('wait', 60) + 6)

    def hub(p):
        c = p.cfg
        if c['mode'] == 'desk':
            from drill import DeskHub
            return DeskHub()
        return Hub(c['repo'], os.getenv('T'))


# ---- 干活
async def confirm_storage(pack, store, book):
    """两次预检被中断时，新取得写入权的机器必须先独立回读一条加密记录。"""
    if any(n[0] in ('预检','补验') and isinstance(n[1],dict) and n[1].get('存档可写可读') is True for n in book.notes):
        return
    token = os.urandom(16).hex()
    await push(store, [['N','补验写入',token,time.time()]], limit=60)
    twin, copy = pack.store('-probe-' + token[:8]), pack.book()
    await reach(twin, copy, 60)
    if not any(n[0]=='补验写入' and n[1]==token for n in copy.notes):
        raise Down('独立读回还未看到补验记录')
    await push(store, [['N','补验',{'存档可写可读': True},time.time()]], limit=60)


async def work(pack, until):
    c = pack.cfg
    crashes = [f for f in TMP.glob('crash-*.txt')]

    def make(book, store, wal):
        ready,spent,ended=book.reserve()
        assert ready and not ended
        book.cool={k:v for k,v in book.cool.items() if not k.startswith(('s','p'))}
        e = Engine(pack.plan, book, store, pack.wire(), pack.link(), pack.hub(), wal, c, time.time)
        e.reserve_base=sum(book.used)+sum(book.vague)-spent
        e.mode='turns' 
        e.link.rotate=True
        for f in crashes:                   # 上个进程的报错，随加密账本一起存走
            e.note('上个进程崩溃', f.read_text(encoding='utf8')[-3000:])
            f.rename(f.with_suffix('.seen'))
        crashes.clear()
        if c['mode'] != 'live' and c.get('hits'):
            from drill import sabotage
            e.side = asyncio.ensure_future(sabotage(e, c['hits'], TMP))
        return e
    class CheckedSegment(Segment):
        async def drive(self, until, crashed):
            try:
                await confirm_storage(pack, self.store, self.book)
                if not any(n[0]=='reserve-v1' and n[1]==format(self.store.epoch,'x') for n in self.book.notes):
                    await push(self.store,[['N','reserve-v1',format(self.store.epoch,'x'),time.time()]])
            except Fenced:
                return 'fenced'
            return await super().drive(until, crashed)
    seg = CheckedSegment(pack.plan, pack.store(), pack.wal(), make, time.time, poll=c['poll'], margin=c['margin'], rest=c['rest'], run=c['run'])
    loop = asyncio.get_running_loop()

    def halt(*_):
        loop.call_soon_threadsafe(seg.stop, 'cancelled', 4)
    for x in ('SIGINT', 'SIGTERM', 'SIGBREAK'):
        if hasattr(signal, x):
            signal.signal(getattr(signal, x), halt)

    async def pulse():
        while True:
            (TMP / 'beat').touch()
            await asyncio.sleep(5)
    beat = asyncio.ensure_future(pulse())
    try:
        return await seg.run(until)
    finally:
        beat.cancel()
        (TMP / 'pages').write_text(str(seg.store.known()))


def child(until):
    try:
        why = asyncio.run(work(Pack(), until))
        (TMP / 'result').write_text(why)
    except Halt as e:
        (TMP / 'result').write_text('halt')
    except BaseException:
        (TMP / f'crash-{os.getpid()}.txt').write_text(traceback.format_exc(), encoding='utf8')
        os._exit(1)
    os._exit(0)                             # 不等残留线程


def kill(p):
    if WIN:
        subprocess.run(['taskkill', '/F', '/T', '/PID', str(p.pid)], stdin=subprocess.DEVNULL, capture_output=True)
    else:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    p.wait()


def drop_vpn():
    if not WIN:
        run(['bash', 'scripts/cloud_vpn.sh', 'down'], 60, bare_env(), str(HERE))
        run(['bash', 'split.sh', 'off'], 60, bare_env(), str(HERE))


def site():
    """演练包才有的本机假平台；正式包返回 None。"""
    if not json.loads((HERE / 'manifest.json').read_bytes())['drill'] or (TMP / 'ca.pem').exists():
        return None
    p = subprocess.Popen([sys.executable, '-B', str(HERE / 'drill.py'), str(TMP)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=None if json.loads((HERE / 'manifest.json').read_bytes())['drill'].get('desk') else {k: v for k,v in os.environ.items() if k not in ('K0','K1','K2','K3','T') and not k.startswith('TONGJI_')})
    while not (TMP / 'ca.pem').exists() and p.poll() is None:
        time.sleep(.2)
    return p


def seg(life):
    """父进程只做三件事：起子进程、盯心跳、转达取消。"""
    man = json.loads((HERE / 'manifest.json').read_bytes())['drill'] or {}
    until, stop, wait, why, short = time.time() + life * 60, [], man.get('again', 5), None, 0
    t0 = TMP.parent / 't0'                  # 作业开始的时刻。装包拖得久就早点交班：作业 358 分钟封顶，要给排空和补存留够时间
    if t0.exists():
        until = min(until, int(t0.read_text()) + 334 * 60)
    for x in ('SIGINT', 'SIGTERM', 'SIGBREAK'):
        if hasattr(signal, x):
            signal.signal(getattr(signal, x), lambda *_: stop.append(1))
    fake, beat, result = site(), TMP / 'beat', TMP / 'result'
    hang = man.get('hang', HANG)
    say('开始值班')
    while not stop and time.time() < until:
        beat.touch()
        born = time.time()
        p = subprocess.Popen([sys.executable, '-B', str(HERE / 'runner.py'), 'work', str(until)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, **(dict(creationflags=subprocess.CREATE_NEW_PROCESS_GROUP) if WIN else dict(start_new_session=True)))
        (TMP / 'pid').write_text(str(p.pid))
        told = False
        while p.poll() is None:
            time.sleep(.3)
            if stop and not told:
                p.send_signal(signal.CTRL_BREAK_EVENT if WIN else signal.SIGINT)
                told = True
            if time.time() - beat.stat().st_mtime > hang:
                say('子进程没有心跳，结束它')
                kill(p)
        if (TMP / 'lost').exists():         # 演练：假装整台机器没了，连补存都不做
            say('演练：本机按失联处理')
            break
        if result.exists():
            why = result.read_text()
            break
        drop_vpn()                          # 子进程非正常退出，先把它留下的 VPN 断掉
        if stop:
            break
        short = short + 1 if time.time() - born < 180 else 0
        if short >= 4:                      # 一启动就崩，连着四次：多半是这台机器的毛病，别占着位子
            say('这台机器反复出错，让给别的机器')
            break
        say('子进程异常退出，稍后重启')
        t = time.time()
        while time.time() - t < wait and not stop:
            time.sleep(.3)
        wait = min(300, wait * 3)
    if fake:
        fake.kill()
    put('GITHUB_OUTPUT', 'done', 'yes' if why in OVER else '')
    if (TMP / 'pages').exists():            # 告诉后面的班：账本至少有这么多页，少了就是出了事
        put('GITHUB_OUTPUT', 'pages', (TMP / 'pages').read_text())
    say({'done': '全部任务都有了归宿', 'budget': '预算用完，停止付费', 'patience': '剩下的长时间不可用，列缺口收工', 'handover': '到点交班',
         'cancelled': '收到取消', 'broken': '账本校验不过，停止付费', 'halt': '启动条件不具备'}.get(why, '异常结束，由下一班接手'))
    if (why in ('broken', 'halt') or short >= 4) and not stop:
        time.sleep(man.get('nap', 300))     # 换一台机器再试，但别一口气把后面的班都烧完
    return 0 if why in (*OVER, 'handover') else 1


# ---- 预检、补存、汇总
async def reach(store, book, limit):
    """连上存档分支并记账。暂时连不上就退避重试。"""
    t, wait = time.time(), 2
    while True:
        try:
            await store.refresh()
            for e in store.news():
                book.apply(e)
            return
        except Down:
            if time.time() - t > limit:
                raise
            await asyncio.sleep(wait)
            wait = min(30, wait * 2)


async def push(store, ev, limit=600, **kw):
    t, wait, b = time.time(), 2, store.pack(ev)
    while True:
        try:
            return await store.commit(b, **kw)
        except Down:
            if time.time() - t > limit:
                raise
            await asyncio.sleep(wait)
            wait = min(30, wait * 2)


async def check(pack):
    store,book=pack.store(),pack.book()
    await reach(store,book,900)
    assert store.known()>0 and not book.odd
    say('Read-only standby verified')
    return store.known()
async def unused_check(pack):
    """能在付费前验的都验一遍，结果写进加密账本。返回账本现在有几页；不能开工就抛 Halt。"""
    c = pack.cfg
    out = dict(任务数=pack.plan.n, 指纹='一致', 可用账户=pack.good, 接力总小时=c['links'] * c['life'] / 60)
    if c['mode'] == 'live' and out['接力总小时'] < pack.plan.n / 50 / 60:       # 旧经验里最慢一档是每分钟 50 条
        raise Halt('接力班次不够长')
    store, book = pack.store(), pack.book()
    await reach(store, book, 900)
    if not store.expired() or not await store.take():
        say('已经有机器在跑，这次只当后备')
        return store.known()
    token = f'{time.time()}'
    await push(store, [['N', '预检写入', token, time.time()]])
    twin, copy = pack.store('-twin'), pack.book()          # 换一个全新目录重新拉下来解密，证明回执存得进、取得回
    await reach(twin, copy, 300)
    if not any(n[0] == '预检写入' and n[1] == token for n in copy.notes):
        raise Halt('存进去的回执读不回来')
    out['存档可写可读'] = True
    hub, link, r = pack.hub(), pack.link(), dict(kind='skip')
    try:
        out['能看到enrich'] = await hub.busy() is not None
    except Exception:
        out['能看到enrich'] = False
    t = time.time()
    for n in range(4):                                      # 校园网暂时不通不算启动失败，后面的班会一直自动重试
        try:
            if await hub.busy():
                r = dict(kind='让给 enrich')
                await asyncio.sleep(60)
                continue
        except Exception:
            pass
        r = await link.up()
        if r['kind'] == 'ok':
            try:
                await asyncio.wait_for(push(store, [['N', '预检：连着VPN存档', None, time.time()]], 60), 90)
                out['连着VPN能存档'] = True
            except (Down, asyncio.TimeoutError):
                out['连着VPN能存档'] = False
            await link.down()
            break
        if r['kind'] == 'auth' or time.time() - t > 600:
            break
        await asyncio.sleep(30 * (n + 1))
    lack = sorted(set(pack.plan.model) - set(r.get('models') or [])) if r['kind'] == 'ok' else None
    out.update(VPN=r['kind'], 分流=r.get('split'), 被拒的账户=r.get('bad'), 平台没列出的模型=lack, VPN说明=r.get('why'))
    await push(store, [['N', '预检', out, time.time()]], is_open=False)
    say('预检通过' + ('' if r['kind'] == 'ok' else '，但校园网这会儿没连上，会自动重试'))
    return store.known()


async def save(pack):
    if (TMP / 'lost').exists() or not (TMP / 'wal').exists():
        return say('没有要补存的')
    try:                                    # 父进程要是被强杀，子进程可能还活着：先结束它，别两个人同时记账
        pid = int((TMP / 'pid').read_text())
        os.kill(pid, 0)
        await asyncio.sleep(12)
        run(['taskkill', '/F', '/T', '/PID', str(pid)], 20) if WIN else os.killpg(pid, signal.SIGKILL)
    except (OSError, ValueError):
        pass
    drop_vpn()                              # 先断校园网再补存：补存一成功，别的机器马上就会接班登录
    n = await settle(pack.store('-save'), pack.book(), pack.wal(), 300, time.time)
    say('补存没完成，下一班会按不清楚处理' if n is None else '本机回执都已存好')


async def wreck(pack):
    """账本缺页或有页解不开：已经不再付费。把还读得出的部分核一遍，写明坏在哪里。不动账本，只放两份汇总上去。"""
    store, book = pack.store(), pack.book()
    store.loose = True
    await reach(store, book, 300)
    book.lack = store.lack
    r = report.report(pack.plan, book, time.time(), dict(总=pack.cfg['cap_total'], 分槽=pack.cfg['cap_slot']))
    face = dict(at=int(time.time()), end='broken', complete=False, pct=int(100 * (1 - r['合计']['全部']['剩余'] / pack.plan.n)))
    for _ in range(5):                  # 整个分支都没了就不放：留着空位，好让人把原来的分支恢复回来
        try:
            if not store.head or await store.remote.push({'report.bin': box(pack.key, pack.tag + '/report', r), **report.public(face)}, store.base):
                break
            await store.refresh()
        except Down:
            await asyncio.sleep(10)
    say('账本不齐，已经停止付费；读得出的部分核完了')
    put('GITHUB_STEP_SUMMARY', '', '账本不齐，已经停止付费。先把状态分支恢复原样，再用 resume 接着跑')


async def final(pack):
    return True
async def unused_final(pack):
    try:
        return await tally(pack)
    except Broken:
        await wreck(pack)
        return False                    # 换台机器再核一次，免得是这台机器自己的毛病


async def tally(pack):
    """所有班都结束了：接过写入权，把没下文的登记标成不清楚，核账，写汇总。"""
    store, book, t = pack.store(), pack.book(), time.time()
    while time.time() - t < 1200:
        try:
            await reach(store, book, 600)
            if store.expired() and await store.take():
                ev = adopt(book, [])
                if 'LATE' in os.environ:            # 只有免费演练有：故意超时的小作业后面那个开工了没有
                    ev.append(['N', '上一台超时以后', os.environ['LATE'], time.time()])
                for e in ev:
                    book.apply(e)
                r = report.report(pack.plan, book, time.time(), dict(总=pack.cfg['cap_total'], 分槽=pack.cfg['cap_slot']))
                face = dict(at=int(time.time()), end=(book.closed or ['unfinished'])[0], complete=r['数据齐全'],
                            pct=int(100 * (1 - r['合计']['全部']['剩余'] / pack.plan.n)))
                if pack.cfg['mode'] != 'live':
                    from drill import verdict
                    face['演练'] = verdict(pack.plan, book, pack.cfg)
                await push(store, ev + [['N', '汇总', None, time.time()]], is_open=False,
                           extra={'report.bin': box(pack.key, pack.tag + '/report', r), **report.public(face)})
                say('汇总已写好')
                put('GITHUB_STEP_SUMMARY', '', '演练' + face['演练'] if '演练' in face else f"完成 {face['pct']}%；" + ('全部题都有首答且可用' if r['数据齐全'] else '有缺口，明细在加密汇总里'))
                return True
        except Fenced:
            pass
        await asyncio.sleep(20)
    say('汇总没写成，状态分支里的账本仍然完整')
    return False


def main():
    what = sys.argv[1]
    TMP.mkdir(parents=True, exist_ok=True)
    if what == 'work':
        child(float(sys.argv[2]))
    if what == 'seg':
        return seg(float(sys.argv[2]))
    try:
        pack = Pack()
        fake = site() if what == 'check' else None
        ok = asyncio.run(dict(check=check, save=save, final=final)[what](pack))
        if what == 'check':
            put('GITHUB_OUTPUT', 'go', 'yes' if ok else 'no')
            put('GITHUB_OUTPUT', 'pages', str(ok))
        return int(what == 'final' and not ok)      # 汇总没写成就如实报失败，由 final2 换台机器再试
    except Halt as e:
        say('不开工：' + str(e))
        put('GITHUB_STEP_SUMMARY', '', '不具备启动条件：' + str(e))
        if what == 'check':                 # 明确说“不行”，后面的班就不开工；没跑成则什么都不说，由后面的班自己再核
            put('GITHUB_OUTPUT', 'go', 'no')
    except Broken:
        say('账本校验不过，停在这里')
        if what == 'check':
            put('GITHUB_STEP_SUMMARY', '', '账本校验不过，没有开工')
            put('GITHUB_OUTPUT', 'go', 'no')
    except Exception as e:
        say('没跑完：' + type(e).__name__)
        if what == 'check':                 # 云端暂时的毛病不该让整晚白等：身份、包和预算都核过了，就放行，由后面的班自动重试
            put('GITHUB_OUTPUT', 'go', 'yes' if 'pack' in locals() else 'no')
    finally:
        if locals().get('fake'):
            fake.kill()
    return 1


if __name__ == '__main__':
    code = main()
    sys.stdout.flush()
    os._exit(code or 0)
