"""一台机器的一段班：等写入权，接手前任留下的登记，发题，到点交班。正式运行和虚拟演练用的是同一份代码。"""
import asyncio, threading, sqlite3
from ledger import RANK, Book
from store import Broken, Down
from seal import box, unbox


class Wal:
    """本机流水账。写出第一个字节之前先记一笔；程序崩了重启，靠它分清哪些发过、哪些没发。
    每条都直接交给操作系统，不留在程序自己的缓冲里：进程没了，内容还在；整台机器没了，盘也没了，强制刷盘帮不上忙。"""

    def __init__(w, path, key):
        w.path, w.key, w.lock = path, key, threading.Lock()
        w.f = open(path, 'ab', buffering=0)
        # 仅本机存放。0 排队，1 已取得发送权，2 已原子撤回。失去本机盘时保持未知。
        w.db = sqlite3.connect(str(path)+'.queue', timeout=10, check_same_thread=False)
        w.db.execute('PRAGMA journal_mode=WAL')
        w.db.execute('PRAGMA synchronous=FULL')
        w.db.execute('CREATE TABLE IF NOT EXISTS Q(rid TEXT PRIMARY KEY, phase INTEGER, proof BLOB)')

    def reserve(w, events):
        rows = [(rid, box(w.key, 'queue/'+rid, [k,h], 1)) for _,rid,k,n,i,cost,h,t in events]
        with w.lock, w.db:
            w.db.executemany('INSERT INTO Q VALUES (?,0,?)', rows)

    def reclaim(w):
        # 与发送前的 0→1 在同一台机器上竞争。即使旧线程迟醒，也不能再次拿到发送权。
        with w.lock, w.db:
            w.db.execute('UPDATE Q SET phase=2 WHERE phase=0')
            proofs = list(w.db.execute('SELECT rid,proof FROM Q WHERE phase=2'))
        for rid,proof in proofs:
            try:
                k,h = unbox(w.key,'queue/'+rid,proof)
            except Exception:
                continue
            yield ['Q',rid,k,h]

    def put(w, e):
        raw = box(w.key, 'wal', e, 1).hex().encode() + b'\n'
        with w.lock:
            if e[0] == 'S':
                with w.db:
                    if w.db.execute('UPDATE Q SET phase=1 WHERE rid=? AND phase=0',(e[1],)).rowcount != 1:
                        raise ConnectionError('此登记已撤回或没有本机发送权')
            if w.f.write(raw) != len(raw):
                raise OSError('本机流水账未写全')

    def load(w):
        out = [['strict']]
        try:
            out.extend(w.reclaim())
        except sqlite3.Error:
            pass  # 无可靠本机凭据就维持未知
        for line in open(w.path, 'rb').read().split(b'\n'):
            try:
                out.append(unbox(w.key, 'wal', bytes.fromhex(line.decode())))
            except Exception:
                continue                # 断电时写了一半的最后一行
        return out


def adopt(book, lines):
    """接手：每条没有下文的登记都要有归宿。
    本机盘上有回执的补交；写过字节却没回执的算不清楚；确证没写过的撤回；别的机器留下的一律算不清楚。"""
    mine, sent, got, pending = set(), set(), {}, {}
    strict = False
    for e in lines:
        if e[0] == 'strict':
            strict = True
        elif e[0] == 'Q':
            pending[e[1]] = tuple(e[2:])
        elif e[0] == 'E':
            mine.add(f'{e[1]:x}')
        elif e[0] == 'S':
            sent.add(e[1])
        elif e[0] in 'DFUR' and RANK[e[0]] > RANK[got.get(e[1], 'I')[0]]:
            got[e[1]] = e
    out = []
    for rid, x in book.at.items():
        if rid in got and RANK[got[rid][0]] > RANK[x.code]:
            out.append(got[rid])
        elif (x.code == 'I' or (x.code == 'U' and x.why == '前任失联')) and rid not in got and rid not in sent and rid.split('.')[0] in mine and pending.get(rid) == (x.k,x.sha):
            out.append(['R',rid,'本机原子撤回，确证未发'])
        elif x.code == 'I' and rid not in got:
            if rid.split('.')[0] not in mine:
                out.append(['U', rid, '前任失联', x.t, 0, None, None])
            elif strict or rid in sent:
                out.append(['U', rid, '程序重启时在途', x.t, 0, None, None])
            else:
                out.append(['R', rid, '程序重启，确证没发'])
    return out


async def late(store, book, lines):
    """写入权已经换人：只补交自己登记过的那些的下文，不碰别的。返回补了几条。"""
    epochs = [e[1] for e in lines if e[0] == 'E']
    mine = {f'{x:x}' for x in epochs}
    ev = [e for e in adopt(book, lines) if e[1].split('.')[0] in mine]
    if ev:
        store.epoch = epochs[-1]
        await store.commit(store.pack(ev, late=True))
        for e in ev:
            book.apply(e)
    return len(ev)


class Segment:
    def __init__(s, plan, store, wal, make, now, poll=25, margin=300, rest=(30, 60), run=''):
        s.plan, s.store, s.wal, s.make, s.now = plan, store, wal, make, now
        s.poll, s.margin, s.rest, s.run_id = poll, margin, rest, run
        s.book = Book(plan.n, plan.need, plan.price)
        s.engine, s.why, s.away = None, None, 0
        s.owe = True            # 本机盘上也许还有没交的回执（上个进程留下的，或者放手时没交成）

    def absorb(s):
        for e in s.store.news():
            s.book.apply(e)

    def stop(s, why, quick=None):
        """外面来的停止请求（用户取消）。正在发题就让主循环收尾，正在候补就直接退出。"""
        s.why = why
        if s.engine:
            s.engine.quick = quick
            s.engine.stop(why)

    async def run(s, until):
        """返回 done 全部有归宿；handover 到点交班；broken 账本损坏；cancelled 用户取消。"""
        pause = 2
        while not s.why:
            if s.now() >= until - s.margin:
                return 'handover'
            try:
                await s.store.refresh()
                s.absorb()
                old = s.store.lease
                same = bool(old) and old['owner'].split('#')[0] == s.store.owner.split('#')[0]
                if s.owe and not same:      # 马上补交，别留到下班：那时别的机器可能已经收工，其中“其实没发过”的题就没人做了
                    await late(s.store, s.book, s.wal.load())
                    s.owe = False
                if s.book.closed:
                    return 'done'
                ready,spent,ended=s.book.reserve()
                if ended or spent>=999.8:return 'done'
                if not ready:
                    await asyncio.sleep(60)
                    continue
                s.poll=5
                if s.book.closed and not s.reopen():
                    return 'done'
                if s.now() >= s.away and (s.store.expired() or same):
                    if await s.store.take():
                        crashed = bool(old) and old['open']         # 对方不是正常交班，VPN 可能还挂着
                        why = await s.drive(until, crashed)
                        s.owe = True
                        if why == 'swap':           # 这台机器连不上校园网：让出十分钟，没人接再自己来
                            s.away = s.now() + 600
                        elif why != 'fenced' and not (why == 'done' and s.reopen()):
                            return why
                        continue
                    s.absorb()
                pause = 2
                await asyncio.sleep(s.poll)
            except Broken as e:
                s.error = str(e)
                return 'broken'
            except Down:
                await asyncio.sleep(pause)
                pause = min(30, pause * 2)
        return s.why

    def reopen(s):
        """收了工还要不要接着做。
        因“全部做完”收的工，后来又冒出没发的题（停住的旧机器醒来，说它登记的那些其实没发），同一轮里就接着做；
        因预算或久等收的工，只有作者明确发起新一轮接续才重新打开，同一轮里的机器绝不自己复活。"""
        left = s.book.left()
        return (s.book.closed[0] == 'done' or s.book.closed[2] != s.run_id) and left['open'] + left['wait'] > 0

    async def drive(s, until, crashed):
        s.engine = e = s.make(s.book, s.store, s.wal)
        try:
            for x in adopt(s.book, s.wal.load()):
                e.put(x, move=False)
            s.wal.put(['E', s.store.epoch])
            if s.book.closed:
                e.put(['O', s.run_id, s.now()])
            if s.store.epoch > 1:               # 上一任刚退出或失联，隔一会儿再登 VPN，免得两个会话互相影响
                e.next_login = s.now() + s.rest[crashed]
            if s.why:
                e.stop(s.why)
            return await e.run(until)
        finally:
            s.engine = None


async def settle(store, book, wal, limit, now):
    """收尾补存：主程序已经不在了，把本机盘上还没进云端的回执交上去。写入权若已换人，就只补交回执。"""
    t, pause = now(), 1
    lines = wal.load()
    epochs = [e[1] for e in lines if e[0] == 'E']
    while epochs and now() - t < limit:
        try:
            await store.refresh()
            for e in store.news():
                book.apply(e)
            ev = adopt(book, lines)
            held = store.lease and store.lease['owner'].split('#')[0] == store.owner.split('#')[0]
            if held:
                if not ev and not store.lease['open']:
                    return 0
                if not await store.take():
                    continue
                await store.commit(store.pack(ev), is_open=False)
            else:
                return await late(store, book, lines)
            return len(ev)
        except Down:
            await asyncio.sleep(pause)
            pause = min(15, pause * 2)
    return None if epochs else 0
