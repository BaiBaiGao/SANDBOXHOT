"""发题主循环。只看任务编号、模型名、账户槽和连接状况来排队，从不看题目和回答内容。

一条铁律：先把“要发哪道题”存进云端并得到确认，才发送；拿到回执先落本机盘，再存云端。
"""
import os,re,asyncio, collections, heapq, json, math
import report
from ledger import IDLE
from store import Broken, Down, Fenced

BASE = dict(
    flush=12, beat=60, ttl=300, deadman=150,        # 存云端的节奏；超过 deadman 秒没有确认就停发
    start=1, top=5, spare=2, most=7, total=16,      # 每账户从 1 条试到 top 条；拖太久的不占名额，最多再补 spare 条；most 和 total 是硬上限
    slow_after=8, window=90, ready_max=60,
    drain=300, yield_drain=30, grace=45, hub_poll=15, stall=25, still=60,
    session=5400,           # 一次 VPN 会话没有超过 101 分钟的先例，满 90 分钟就主动排空重连
    login_net=[20, 60, 120, 300, 600], login_auth=[300, 900, 1800], logins_hour=14,
    swap=4,                 # 网络原因连着几次登不上，就把写入权让给另一台机器
    patience=6 * 3600,      # 连得上、却这么久一条正常回答都拿不到，才收工列缺口；断网的时间不算
    turn=300, taste=30, lot=500,    # 分流不成、轮流来的时候：一轮最多 turn 秒、每账户最多 lot 道主模型题；还没测过快慢的头一轮只登记 taste 秒的量
    rest_idle=900, cool=1., last_call=600, run='', slow=[], cap_total=None, cap_slot=None, serial=False,
)
KEY = '钥匙或额度'
# 连着几次不正常就先停一停：几次，头一回停多少秒，最长停多少秒。后三种会白白用掉题目；被拒的没有推理，多试几道不亏
TRIP = {'请求被拒': (10, 900, 3600), '连续失败': (3, 60, 900), '返回的不是回答': (1, 120, 1200), '接口漂移': (5, 900, 3600)}

AGAIN = dict(reject=60)


def evidence(raw):
    """错误响应里带有回答、用量或计费痕迹时，不能断定未推理。"""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return any(x in (raw or '').lower() for x in ('"choices"', '"usage"', '"completion_tokens"', '"total_tokens"', '"output_tokens"', '"cost"'))
    return any(isinstance(d, dict) and any(k in d for k in (
        'choices', 'usage', 'completion_tokens', 'total_tokens', 'output_tokens', 'cost', 'output', 'response_id'))
        for d in (data, data.get('error'), data.get('data'))) if isinstance(data, dict) else False


def money_text(raw):
    return any(w in (raw or '').lower() for w in ('额度', '余额', '欠费', 'quota', 'balance', 'insufficient', 'billing'))


def judge(r):
    """把一次请求的结局归类：D 首答，F 明确没推理，U 不清楚。返回（类，原因，是否可能扣费）。"""
    if r['phase'] == 'unsent':
        return 'F', 'connect', False
    if r['phase'] == 'lost':
        return 'U', r.get('why') or 'lost', True
    c = r['http']
    if c == 200:
        return 'D', '', True
    if c >= 500 or evidence(r.get('raw')):
        return 'U', f'http{c}', True
    if c == 429:
        return 'F', 'throttle', False
    if c in (401, 402) or c == 403 and money_text(r['raw']):
        return 'F', 'auth', False
    if c in (400, 403, 404, 405, 413, 415, 422):       # 可能只是这一道题被拒，不能一次就断定钥匙或模型坏了
        return 'F', 'reject', False
    return 'U', f'http{c}', True


class Pace:
    """每个账户自己的并发档位：从 1 开始，确实更快才加一档，变慢或报错就退。"""

    def __init__(p, cfg, t):
        p.c, p.L, p.prev, p.hold = cfg, cfg['start'], None, 0         # prev 有值表示刚加了一档，正在和加之前的速度比
        p.strict = 0                    # 被限流后的一小时里，慢题也算占名额，绝不多开
        p.lat = [collections.deque(maxlen=40), collections.deque(maxlen=20)]    # 快模型、慢模型分开记
        p.reset(t)

    def reset(p, t):
        p.t0, p.n, p.bad = t, 0, 0

    def land(p, sec, slow):
        p.n += not slow
        p.lat[slow].append(sec)

    def speed(p, slow):
        """一条连接正常时每秒能完成几题，去掉最慢的一成再平均。"""
        a = sorted(p.lat[slow])
        if len(a) < 5:
            return .3 if slow else 1.5
        a = a[:max(1, int(len(a) * .9))]
        return min(5., 1 / max(.05, sum(a) / len(a)))

    def step(p, t, room):
        if p.bad:
            p.L, p.prev, p.hold = max(1, p.L - 1), None, t + 600
            p.reset(t)
        elif t - p.t0 >= p.c['window'] and p.n >= 20:
            x = p.n / (t - p.t0)
            if p.prev is not None and x < p.prev * 1.08:        # 加了一档没更快：退回去，半小时后再试
                p.L, p.prev, p.hold = max(1, p.L - 1), None, t + 1800
            elif t >= p.hold and p.L < p.c['top'] and room > 0:
                p.L, p.prev = p.L + 1, x
            else:
                p.prev = None
            p.reset(t)

    def halve(p, t):
        wait = 600 if t > p.strict else 1800                # 短时间内又被限流，下次加档隔久一点
        p.L, p.prev, p.hold, p.strict = max(1, p.L // 2), None, t + wait, t + 3600
        p.reset(t)


class Engine:
    quick = None            # 被取消时只剩几秒，用它压缩收尾时间

    def __init__(s, plan, book, store, wire, link, hub, wal, cfg, now):
        s.plan, s.book, s.store, s.wire, s.link, s.hub, s.wal, s.now = plan, book, store, wire, link, hub, wal, now
        s.cfg = {**BASE, **cfg}
        t = now()
        s.N = range(len(book.hold))
        s.models = sorted(set(plan.model))
        s.fast = [m for m in s.models if m not in s.cfg['slow']]
        s.slow = [m for m in s.models if m in s.cfg['slow']]
        s.pool = [{m: [] for m in s.models} for _ in s.N]       # 还没登记的题，按固定乱序
        s.later = []                                            # 隔一阵才能再试的题：（什么时候，题号）
        s.held = bytearray(book.n)                              # 是否在 pool 或 later 里
        s.ready = [{m: collections.deque() for m in s.models} for _ in s.N]     # 已登记、云端已确认、还没发
        s.air = [{} for _ in s.N]                               # 在途 rid -> (t0, k, m)
        s.out, s.pace = [], [Pace(s.cfg, t) for _ in s.N]
        s.row = collections.defaultdict(lambda: collections.defaultdict(list))      # 每个范围上次正常以后，各种不正常的来自哪个（账户，模型）
        s.bad = {}                              # 每个范围上次正常以后，最近一次不正常是什么时候
        s.seqno, s.why, s.halt = 0, None, False                 # why 一旦有值就不再登记和发送；halt 才结束循环
        s.up = s.going = s.give = False
        s.good, s.vet = set(s.N), set()
        # 一小时内有机器查明“连着隧道存不了档”，就直接轮流，别再花几分钟重新试一遍
        s.mode, s.blocked = 'turns' if any(n[0] == '改为轮流' and t - n[2] < 3600 for n in book.notes) else 'split', 0
        s.mail_bad = None
        s.trouble = collections.deque(maxlen=20)
        s.last_land = s.last_tick = s.born = t
        s.idle = 0                              # 连着却没有收成的累计秒数，跨班延续，见 run
        s.wake, s.kick, s.seen, s.since, s.resting = asyncio.Event(), asyncio.Event(), None, 0, False
        s.logins = collections.deque(maxlen=50)
        s.next_login, s.fails = t, 0
        s.fires, s.rate, s.count = set(), collections.deque(), collections.Counter()
        s.peak = 0

    # ---- 小工具
    async def nap(s, sec):
        await asyncio.sleep(sec)

    async def doze(s, sec, kick=False):
        t = s.now()
        while not s.halt and s.now() - t < sec and not (kick and s.kick.is_set()):
            await s.nap(min(1, max(.05, sec - (s.now() - t))))

    def put(s, e, move=True):
        """先落本机盘，再进待存队列和账本。"""
        s.wal.put(e)
        s.out.append(e)
        k = s.book.apply(e)
        if k is not None and move:
            s.changed(k)

    def note(s, what, detail=None):
        s.put(['N', what, detail, round(s.now(), 1)])

    def busy(s):
        return sum(map(len, s.air))

    def waiting(s):
        return sum(len(q) for r in s.ready for q in r.values())

    def queued(s):
        return any(q for r in s.pool for q in r.values())

    # ---- 排队
    def backup(s):
        key=os.environ.get('RESERVE_KEY','').strip()
        if not key or s.wire.keys[3]==key:return
        s.wire.keys[3]=key
        s.link.keys[3]=key
        s.link.env['TONGJI_API_KEY']=key
    def load(s):
        if any(n[0]=='account-switch' for n in s.book.notes):s.backup()

        for k in range(s.book.n):
            if s.book.state[k] == IDLE and s.book.gate(k) == 'open':
                s.enter(k)

    def failed(s, k):
        """这道题发出去、对方明确没推理的那几次。"""
        return [x for x in map(s.book.at.get, s.book.tries.get(k, ())) if x.code == 'F' and x.why != 'connect']

    def enter(s, k):
        """有条件的续问一旦获得资格就排到最前，免得最后剩一条长尾。
        试过没成的排到最后，而且隔一阵再试：同一道题不会反复挡在队头，也不会几秒内就把机会用完。"""
        if s.held[k]:
            return
        s.held[k], bad = 1, s.failed(k)
        due = max((x.t0 + x.sec + s.cfg['cool'] * AGAIN[x.why] * 2 ** (sum(y.why == x.why for y in bad) - 1) for x in bad if x.why in AGAIN), default=0)
        if due > s.now():
            heapq.heappush(s.later, (due, k))
        else:
            heapq.heappush(s.pool[s.plan.slot[k]][s.plan.model[k]], ((-1 if k in s.book.need else s.plan.key[k]) + (len(bad) << 48), k))

    def ripen(s):
        """隔够时间的题放回队里。"""
        while s.later and s.later[0][0] <= s.now():
            k = heapq.heappop(s.later)[1]
            s.held[k] = 0
            if s.book.state[k] == IDLE and s.book.gate(k) == 'open':
                s.enter(k)

    def changed(s, k):
        """一道题的结论变了：自己可能要重新排队，后续题可能因此获得资格。"""
        for j in [k, *s.book.moved(k)]:
            if s.book.state[j] == IDLE and s.book.gate(j) == 'open':
                s.enter(j)

    def absorb(s):
        for e in s.store.news():
            k = s.book.apply(e)
            if k is not None:
                s.changed(k)

    # ---- 冷却。范围有四种：全部主模型或全部补充模型 all:，整个账户 s0，某个模型 m:名字，某账户的某模型 p0:名字
    def scopes(s, i, m):
        return 'all:' + ('slow' if m in s.slow else 'main'), f's{i}', f'm:{m}', f'p{i}:{m}'

    def cold(s, c):
        """返回（还在冷却，刚过冷却只放一道题探路）。"""
        z = s.book.cool.get(c)
        if not z or not z[1]:
            return False, False
        if s.now() < z[0] or (z[2] == KEY and c[0] == 's' and int(c[1:]) not in s.vet):
            return True, False
        return False, True

    def load_in(s, c, ev):
        """某个范围内已登记加在途的题数。"""
        n = sum(c in s.scopes(e[4], s.plan.model[e[2]]) for e in ev)
        for i in s.N:
            for m in s.models:
                if c in s.scopes(i, m):
                    n += len(s.ready[i][m]) + sum(x[2] == m for x in s.air[i].values())
        return n

    def room(s, i, m, ev):
        """这个账户的这个模型现在还能登记几题。"""
        lim = 10 ** 9
        if i not in s.good:
            return 0
        for c in s.scopes(i, m):
            shut, half = s.cold(c)
            if shut:
                return 0
            if half:
                lim = min(lim, 1 - s.load_in(c, ev)) if s.turn(c) == (i, m) else 0
        return max(0, lim)

    def turn(s, c):
        """探路的名额给哪个（账户，模型）：模型和账户最近都没出过事的先来，刚失败的排到最后。
        这样只坏了一家时，不会总拿坏的那家去试，连累整个范围。"""
        z = lambda c: s.bad.get(c, 0)
        ok = [(z(f'm:{x}'), x in s.slow, z(f's{j}'), z(f'p{j}:{x}'), j, x) for j in s.good for x in s.models if s.pool[j][x] and c in s.scopes(j, x)
              and not any(s.cold(y)[0] for y in s.scopes(j, x)) and s.afford(j, s.plan.hold[s.pool[j][x][0][1]])]
        return min(ok)[4:] if ok else None

    def chill(s, c, why, sec=0, base=900, most=3600):
        z, t = s.book.cool.get(c) or [0, 0, ''], s.now()
        if t < z[0]:                    # 同一波故障不叠加，最多把时间延长到对方要求的时刻
            if t + sec > z[0]:
                s.put(['Z', c, t + sec, z[1], why, t])
            return
        level = z[1] + 1
        s.put(['Z', c, t + max(sec, s.cfg['cool'] * min(most, base * 2 ** (level - 1))), level, why, t])
        s.count['chill'] += 1
        if why == KEY and c[0] == 's':
            s.vet.discard(int(c[1:]))

    def thaw(s, i, m):
        for c in s.scopes(i, m):
            s.row.pop(c, None)
            s.bad.pop(c, None)
            if s.cold(c)[1]:
                s.put(['Z', c, 0, 0, '恢复', s.now()])

    def trip(s, i, m, why):
        """不正常的先记着，连着够数才停。只有这个组合出事就只停它；同账户换个模型也不行才停账户，同模型换个账户也不行才停模型。"""
        need, base, most = TRIP[why]
        half = [c for c in s.scopes(i, m) if s.cold(c)[1]]
        for c in s.scopes(i, m):
            s.bad[c] = s.now()
            if why == '请求被拒' and c[0] != 'p':       # 没推理，不费钱也不费题，不必牵连别的
                continue
            row = s.row[c][why]
            row.append((i, m))
            if c in half or c[0] == 'p' and half or len(row) >= need and s.wide(c, row):
                row.clear()
                s.chill(c, why, base=base, most=most)

    def wide(s, c, row):
        """够不够停这么大的范围：至少两家连着不行，而且正在途的各家里没有一家是好的。账户里比的是各个模型，别处比的是各个账户。"""
        if c[0] == 'p':
            return True
        a = c[0] == 's'
        sick = {x[a] for x in row}
        live = {(j, y[2])[a] for j in s.N for y in s.air[j].values() if c in s.scopes(j, y[2])}
        return len(sick) > 1 and live <= sick and (c[0] != 'a' or len({m for _, m in row}) > 1)

    # ---- 预算
    def afford(s, i, h):
        c, b = s.cfg, s.book
        if c['cap_slot'] is not None and b.owed(i) + h > c['cap_slot'][i] + 1e-9:
            return False
        return c['cap_total'] is None or sum(map(b.owed, s.N)) + h <= c['cap_total'] + 1e-9

    def broke(s):
        """所有还排着队的题都付不起，而且没有在途的预留可退。"""
        if s.busy() or s.waiting():
            return False
        heads = [(i, q[0][1]) for i in s.N for q in s.pool[i].values() if q]
        return bool(heads) and all(not s.afford(i, s.plan.hold[k]) for i, k in heads)

    # ---- 登记
    def pick(s, box, i, models):
        """几个模型的队列里取固定乱序最靠前的那个。"""
        best = None
        for m in models:
            if box[i][m] and (best is None or box[i][m][0][0] < box[i][best][0][0]):
                best = m
        return best

    def enroll(s, span):
        ev, t = [], s.now()
        if s.why or s.book.closed or (s.mode == 'split' and not s.up):      # 没连上就不登记，免得机器丢了把没发的题也算成不清楚
            return ev
        for i in s.N:
            p, long = s.pace[i], span
            if s.mode == 'turns' and any(s.pool[i][m] for m in s.fast):
                long = min(span, s.cfg['lot'] / (p.L * p.speed(False)))     # 快慢两道差不多同时做完，不为几道慢题占着校园网
            for lane, par in ((s.fast, p.L), (s.slow, 1)):
                slow = lane is s.slow
                most, sec = s.cfg['ready_max'], long
                if s.mode == 'turns':
                    most = s.cfg['lot'] // (4 if slow else 1)
                    sec = long if len(p.lat[slow]) >= 5 else min(long, s.cfg['taste'])
                want = min(most, math.ceil(par * p.speed(slow) * sec) + par)
                want -= sum(len(s.ready[i][m]) for m in lane)
                ok = list(lane)
                while want > 0:
                    m = s.pick(s.pool, i, ok)
                    if m is None:
                        break
                    if s.room(i, m, ev) <= 0:
                        ok.remove(m)
                        continue
                    _, k = heapq.heappop(s.pool[i][m])
                    s.held[k] = 0
                    if s.book.state[k] != IDLE or s.book.gate(k) != 'open':
                        continue
                    if not s.afford(i, s.plan.hold[k]):     # 这道付不起，别的模型可能便宜些
                        s.enter(k)
                        ok.remove(m)
                        continue
                    rid = f'{s.store.epoch:x}.{s.seqno:x}'
                    s.seqno += 1
                    e = ['I', rid, k, 1 + len(s.book.tries.get(k, ())), i, s.plan.hold[k], s.plan.sha(k), round(t, 3)]
                    s.book.apply(e)
                    ev.append(e)
                    want -= 1
        return ev

    # ---- 发送
    def deadman(s):
        return s.cfg['deadman'] if s.mode == 'split' else s.store.term * 2 / 3

    def may_send(s):
        return s.going and not s.why and s.now() - s.store.fresh < s.deadman()

    def next_model(s, i, t):
        p, air, c = s.pace[i], s.air[i], s.cfg
        if c['serial']:
            return None if s.busy() else s.pick(s.ready, i, s.models)
        # 拖太久的不占名额，免得一条堵住一个账户；刚被限流过就老老实实算
        quick = len(air) if t < p.strict else sum(t - x[0] < c['slow_after'] for x in air.values())
        if quick >= p.L or len(air) >= min(p.L + c['spare'], c['most']) or s.busy() >= c['total']:
            return None
        if any(x[2] in s.slow for x in air.values()):
            return s.pick(s.ready, i, s.fast)
        if p.L < 2:
            return s.pick(s.ready, i, s.models)
        return s.pick(s.ready, i, s.slow) or s.pick(s.ready, i, s.fast)

    def launch(s):
        if not s.may_send():
            return
        t = s.now()
        for i in s.N:
            while i in s.good:
                m = s.next_model(i, t)
                if m is None:
                    break
                if any(s.cold(c)[0] for c in s.scopes(i, m)):       # 登记以后才进入冷却：撤回，恢复后重新排
                    s.giveback(i, m, '冷却中，确证没发')
                    continue
                _, k, rid = s.ready[i][m].popleft()
                s.air[i][rid] = (t, k, m)
                s.peak = max(s.peak, s.busy())
                f = asyncio.ensure_future(s.fire(i, m, k, rid))
                s.fires.add(f)
                f.add_done_callback(s.fires.discard)

    def giveback(s, i, m, why, move=True):
        q = s.ready[i][m]
        while q:
            s.put(['R', q.popleft()[2], why], move)

    def mark(s, rid):
        """传输层在写出第一个字节之前调用，只写本机盘。"""
        s.wal.put(['S', rid])

    async def fire(s, i, m, k, rid):
        t0 = s.now()
        try:
            r = await s.wire.call(i, s.plan.wire(k), rid, s.mark)
        except asyncio.CancelledError:
            r = dict(phase='lost', why='连接被收回')
        except Exception as e:
            r = dict(phase='lost', why='内部错误 ' + type(e).__name__)
        try:
            s.land(i, m, k, rid, t0, r)
        except Exception as e:              # 处理结果时自己出错，也要给这道题一个归宿，不能拖垮别人
            s.count['oops'] += 1
            if s.book.at[rid].code == 'I':
                s.put(['U', rid, '内部错误 ' + type(e).__name__, t0, 0, None, r.get('raw')])
        finally:
            s.air[i].pop(rid, None)
            s.last_land = s.now()
            s.wake.set()

    def land(s, i, m, k, rid, t0, r):
        t, p = s.now(), s.pace[i]
        sec, at = round(t - t0, 3), round(t0, 3)
        kind, why, bill = judge(r)
        raw, code = r.get('raw'), r.get('http')
        if kind=='F' and (code==402 or (code in (400,403,429) and re.search(r'insufficient[ _-]?(quota|balance|credits|funds)|quota.{0,30}(exhaust|exceed|deplet)|(?:余额|额度|积分|配额).{0,14}(?:耗尽|不足|用完|为零)|欠费',str(raw),re.I) and not re.search('per minute|rate limit|每分钟',str(raw),re.I))):
            if not any(n[0]=='account-switch' for n in s.book.notes):
                s.note('account-switch',rid)
                s.backup()
                why='connect'

        if kind == 'D':
            status, ans, usage, junk = s.plan.read(k, raw)
            s.put(['D', rid, at, sec, status, ans, usage, raw, r.get('hdr')])
            p.land(sec, m in s.slow)
            s.rate.append(t)
            # 只看元数据：模型名不符、冒出思考、用量异常。偶尔一条算这道题的首答失效；连着五条才算接口变了。
            # 乱答、空答和超长属于回答内容，永远不影响排队。
            if junk:                        # 200 却根本不是回答（多半是维护页面）：一条就停，免得一题题白白作废
                s.trouble.append(t)
                s.trip(i, m, '返回的不是回答')
            elif status in ('metadata', 'reasoning', 'usage'):
                s.trip(i, m, '接口漂移')
            else:
                s.idle = 0
                s.thaw(i, m)
        elif kind == 'F':
            s.put(['F', rid, why, at, sec, code, raw, bill])
            s.count[why] += 1
            if why == 'throttle':
                wait = min(3600, r.get('after') or 0)
                s.chill(f'p{i}:{m}', '限流', wait, base=15, most=600)
                hot = [c for c, z in s.book.cool.items() if c.startswith(f'p{i}:') and z[2] == '限流' and z[0] > t]
                if len(hot) > 1:
                    s.chill(f's{i}', '限流', wait, base=15, most=600)
                p.halve(t)
            elif why == 'auth':
                s.chill(f's{i}', KEY, base=600)
            elif why == 'reject':
                if len(s.failed(k)) < 2 or any(s.cold(c)[1] for c in s.scopes(i, m)):        # 同一道题再次被拒，只说明这道题有问题
                    s.trip(i, m, '请求被拒')
            else:
                s.stumble(i, m, why)
        else:
            s.put(['U', rid, why, at, sec, code, raw])
            s.count['unknown'] += 1
            s.stumble(i, m, why)

    def stumble(s, i, m, why):
        """没拿到回答的失败。连不上只查隧道；可能已经推理的，连着三次就先停一停，之后每次只放一道题探路。"""
        s.trouble.append(s.now())
        s.pace[i].bad += 1
        if why != 'connect':
            s.trip(i, m, '连续失败')

    async def pump(s):
        while not s.halt:
            s.wake.clear()
            s.launch()
            try:
                await asyncio.wait_for(s.wake.wait(), 2)
            except asyncio.TimeoutError:
                pass

    # ---- 存云端
    async def keep(s):
        """每隔十几秒把新回执和下一批登记一起存进云端。存成了，新登记的题才放行。收尾排空时继续存、继续续租。"""
        cost, last = 2., s.now()
        while not s.halt:
            t0 = s.now()
            s.kick.clear()
            if s.mode == 'turns' and s.up:
                await s.nap(1)
                continue
            ev, s.out = s.out, []
            s.ripen()
            if s.mode == 'split':
                new = s.enroll(s.cfg['flush'] + cost + 2)
            else:                       # 轮流时，快轮到连了才登记：断开歇着的时候机器丢了，一道题也不搭进去
                new = s.enroll(s.cfg['turn']) if not s.give and s.next_login - t0 < 15 else []
            if new and hasattr(s.wal, 'reserve'):
                s.wal.reserve(new)  # 先取得本机凭据，远端确认后才会交给网络线程
            if ev or new or t0 - s.store.fresh >= s.cfg['beat']:
                if not await s.mail(s.store.pack(ev + new), lambda: s.halt):
                    s.unsaved = ev, new
                    return
                cost = .7 * cost + .3 * min(20, s.now() - t0)
                for e in new:
                    m = s.plan.model[e[2]]
                    s.ready[e[4]][m].append((s.plan.key[e[2]], e[2], e[1]))
                s.absorb()
                s.wake.set()
            if s.now() - last > 20:
                last = s.now()
                s.check_end()
                if s.mode == 'split':
                    s.tune()
            await s.doze(max(.5, s.cfg['flush'] - (s.now() - t0)), kick=True)

    def tune(s):
        for p in s.pace:
            p.step(s.now(), s.cfg['total'] - sum(q.L for q in s.pace))

    async def mail(s, b, quit, **kw):
        """推一批，暂时失败就退避重推同一份内容，直到成功或 quit() 说不用等了。"""
        wait, kw = 2, dict(ttl=s.ttl(), extra=None if b.late else s.face(), **kw)
        while True:
            try:
                await s.store.commit(b, **kw)
                s.mail_bad = None
                return True
            except Down as e:
                s.count['mail_down'] += 1
                s.oops_mail = str(e)[:200]
                s.mail_bad = s.mail_bad or s.now()
            except Fenced:
                s.stop('fenced')
                return False
            except Broken:
                s.stop('broken')
                return False
            if quit():
                return False
            await s.nap(wait)
            wait = min(20, wait * 2)

    def face(s):
        """公开可见的进度：速度、整数百分比、大概还要几小时。不含题目、答案和分项数字。"""
        t = s.now()
        while s.rate and s.rate[0] < t - 600:
            s.rate.popleft()
        if s.seen is None or t - s.seen[0] > 60:
            left = s.book.left()
            must, may = left['open'] + left['reg'], left['wait']
            speed = len(s.rate) / max(60, min(600, t - s.born))
            eta = [round(must / speed / 3600, 1), round((must + may) / speed / 3600 * 1.3, 1)] if speed else None
            s.seen = t, dict(at=int(t), per_min=round(speed * 60), up=s.up, pct=int(100 * (1 - (must + may) / s.book.n)), hours_left=eta, end=s.why if s.halt else None)
        return report.public(s.seen[1])

    # ---- 看着 VPN
    async def watch(s):
        while not s.halt:
            try:
                x = await s.hub.busy()
            except Exception:
                x = None
            if x is not None:
                if s.give and not x:            # 对方刚退出，缓一缓再登，免得互相影响
                    s.next_login = max(s.next_login, s.now() + s.cfg['grace'])
                s.give = x
            await s.doze(s.cfg['hub_poll'])

    def ttl(s):
        """下一次存档时，给写入权写多长的有效期。轮流的时候要连着校园网几分钟不存档，得写长一些。"""
        return s.cfg['ttl'] if s.mode == 'split' else max(s.cfg['ttl'], s.cfg['turn'] * 3)

    def lost(s):
        """写入权已经换人，或者太久没续上、说不定已经换人：校园网要马上放手，不能为了等几道题把接班的机器挤断。
        多久算太久，以云端写着的为准：刚改成轮流的那一轮，云端写的还是短的那个。"""
        return s.why in ('fenced', 'broken') or s.now() - s.store.fresh > s.store.term

    async def unless_lost(s, job):
        """等一件事做完；中途发现写入权换了人，就不等了，返回空。"""
        job = asyncio.ensure_future(job)
        try:
            while not job.done() and not s.lost():
                await asyncio.wait([job], timeout=1)
            return job.result() if job.done() else None
        finally:
            job.cancel()

    async def drop(s, why, limit, rest=20):
        """停发，等在途的回来，断开。实在等不回来的记为不清楚。"""
        s.going, t = False, s.now()
        while s.busy() and s.now() - t < (min(limit, 5) if s.lost() else limit):
            await s.nap(.5)
        n = s.busy()
        await s.link.down()
        s.wire.reset()
        t = s.now()
        while s.fires and s.now() - t < 20:
            await s.nap(.2)
        s.up = False
        if s.mode == 'split':
            for i in s.N:
                for m in s.models:
                    s.giveback(i, m, '断开前没发')
        s.next_login = max(s.next_login, s.now() + rest)
        s.note('断开', [why, n])

    async def tend(s):
        """该让就让，断了就重连，登录失败按原因退避。任何一步都不等人。"""
        c, tries = s.cfg, 0
        while not s.why:
            t = s.now()
            if s.up or s.resting:
                s.idle += t - s.last_tick
            s.last_tick = t
            if s.up:
                lag = t - s.store.fresh
                old = max((t - x[0] for a in s.air for x in a.values()), default=0)
                hot = sum(t - x < 30 for x in s.trouble)
                calm = t - s.last_land
                if s.give:
                    await s.drop('让出窗口', c['yield_drain'])
                elif lag > s.store.term * .8:
                    await s.drop('云端太久没确认', c['yield_drain'])
                elif s.mode == 'split' and s.mail_bad and t - s.mail_bad > 90:
                    await s.drop('连着隧道时存不进云端', c['yield_drain'])
                    await s.try_turns()
                elif s.mode == 'turns' and not s.busy() and (not s.waiting() or lag > s.deadman()):
                    s.tune()
                    await s.drop('轮换', c['yield_drain'])
                    s.next_login = max(s.next_login, s.quota(), s.logins[-1] + 3600 / c['logins_hour'])     # 把一小时里许可的登录次数匀开用
                elif s.mode == 'split' and t - s.since > c['session'] and not s.mail_bad:
                    await s.drop('例行重连', c['yield_drain'])
                elif s.idle > 600 and calm > 45 and not s.busy() and not s.waiting():
                    s.resting = True                    # 能发的都在冷却：别占着 VPN，隔一阵再来看
                    await s.drop('没有能发的题', 0, c['rest_idle'])
                elif hot >= 2 or tries or not s.going or (calm > c['still'] if not s.busy() else min(old, calm) > c['stall']):
                    s.going = False
                    if await s.unless_lost(s.link.probe()):
                        s.trouble.clear()
                        s.last_land, tries, s.going = s.now(), 0, True
                        s.wake.set()
                    elif s.lost():
                        pass                            # 换人了：下一圈马上断开
                    elif tries:
                        tries = 0
                        await s.drop('隧道不通', 3)
                    else:
                        tries = 1
                        await s.nap(5)
            elif not s.give and t >= s.next_login and s.wanted():
                await s.login()
            await s.nap(1)
        if s.up:
            await s.drop('收尾', c['drain'])

    def wanted(s):
        if s.now() - s.store.fresh > s.deadman():
            return False
        return s.waiting() > 0 or (s.mode == 'split' and s.queued())

    async def try_turns(s):
        """断开以后云端马上通了，而且不是头一回，说明隧道挡住了 GitHub：改成连上发题、断开存档，轮流来。"""
        for _ in range(60):
            if s.mail_bad is None:
                s.blocked += 1
                if s.blocked >= 2:
                    s.mode = 'turns'
                    s.note('改为轮流')
                return
            await s.nap(2)

    def quota(s):
        """最早什么时候才能再登录：任何一小时里不超过 logins_hour 次。"""
        n = s.cfg['logins_hour']
        return s.logins[-n] + 3600 if len(s.logins) >= n else 0

    async def login(s):
        c, t = s.cfg, s.now()
        if t < s.quota():
            s.next_login = s.quota()
            return
        try:                            # 登录前去云端确认写入权还在自己手里：整台机器停过、钟又没走的时候，只有云端知道已经换了人
            if not await s.store.held():
                return s.stop('fenced')
        except Down:
            s.next_login = t + 5
            return
        except Broken:
            return s.stop('broken')
        s.logins.append(t)
        try:
            r = await s.link.up()
        except Exception as e:
            r = dict(kind='net', why=type(e).__name__)
        t = s.now()
        if r['kind'] == 'ok':
            s.fails, s.up, s.last_land, s.since, s.resting = 0, True, t, t, False
            if not r.get('split', True) and s.mode == 'split':
                s.mode = 'turns'
                s.note('改为轮流', '分流没成功 ' + str(r.get('why'))[-120:])
            s.good = set(s.N) - set(r['bad'])
            for i in s.N:
                s.pace[i].reset(t)
            for m in s.models:
                if r['models'] and m not in r['models']:
                    s.chill('m:' + m, '平台列表里没有这个模型')
            s.trouble.clear()
            s.note('连上', sorted(r['bad']))
            s.going = not s.give
            s.wake.set()
            s.kick.set()
            return
        s.resting = False
        gaps = c['login_auth'] if r['kind'] == 'auth' else c['login_net']
        s.next_login = t + gaps[min(s.fails, len(gaps) - 1)]
        s.fails += 1
        s.note('没连上', [r['kind'], s.fails, r.get('why')])
        if r['kind'] == 'net' and s.fails >= c['swap']:         # 也许只是这台机器的出口不通：让给备用机试
            s.stop('swap')

    async def recheck(s):
        """钥匙出问题的账户，用免费的模型列表接口定时复查，好了自动恢复。"""
        last = s.now()
        while not s.halt:
            await s.doze(15)
            t = s.now()
            if not s.going:
                continue
            slow, last = t - last > 600, t if t - last > 600 else last
            for i in s.N:
                z = s.book.cool.get(f's{i}') or [0, 0, '']
                due = z[1] and z[2] == KEY and t >= z[0] and i not in s.vet
                if not due and not (slow and i not in s.good):
                    continue
                ok = await s.link.key_ok(i)
                if ok:
                    s.good.add(i)
                    s.vet.add(i)
                elif ok is False and due:
                    s.chill(f's{i}', KEY, base=600, most=600)       # 免费接口，每十分钟问一次

    # ---- 收尾
    def stop(s, why):
        """停止登记和发送。被接管或账本损坏优先于其他原因。"""
        if not s.why or why in ('fenced', 'broken'):
            s.why = why
        s.going = False
        s.wake.set()

    def check_end(s):
        if s.why:
            return
        if not s.busy() and not s.waiting() and not s.out and not s.queued() and not s.later:
            left = s.book.left()
            if left['open']:
                s.load()                # 不该发生；万一有题漏在队列外，重新排进去
            elif not (left['reg'] or left['wait']):
                s.stop('done')
        elif s.broke():
            s.stop('budget')
        elif s.idle > s.cfg['patience']:
            s.stop('patience')

    def guard(s, f):
        """循环里的意外不许拖垮调度：记一笔，歇一下，接着转。"""
        async def g():
            while not s.halt:
                try:
                    return await f()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    s.count['oops'] += 1
                    s.oops = f'{f.__name__} {type(e).__name__} {e}'[:300]
                    s.note('循环出错', s.oops)
                    await s.nap(5)
        return asyncio.ensure_future(g())

    async def run(s, until):
        """跑到做完、到点交班或被接管。返回原因。"""
        s.unsaved, s.until = ([], []), until
        last = next((n for n in reversed(s.book.notes) if n[0] == '交班'), None)
        if last and last[2] > (s.book.opened or 0):         # 作者重新接续过就从零算起
            s.idle = last[1][3]
        miss = []
        for n in reversed(s.book.notes):
            if n[0] == '连上':
                break
            if n[0] == '没连上':
                miss.append(n)
        if miss and miss[0][1][0] == 'auth':        # 上一任刚被拒登：接着它的间隔等，换机器也不能猛试，免得把账号锁住
            s.fails = sum(n[1][0] == 'auth' for n in miss)
            gaps = s.cfg['login_auth']
            s.next_login = max(s.next_login, miss[0][2] + gaps[min(s.fails, len(gaps)) - 1])
        s.load()
        jobs = pump, keep, tend, watch, check = [s.guard(f) for f in (s.pump, s.keep, s.tend, s.watch, s.recheck)]
        try:
            while not s.why:
                await s.nap(1)
                if s.now() >= until:
                    s.stop('handover')
            await s.wait(tend, s.quick or s.cfg['drain'] + 400)     # 排空并断开；期间 keep 照常存档、续租
            s.halt = True
            s.wake.set()
            await s.wait(keep, s.quick or 200)
            await s.finish()
        finally:
            for j in [*jobs, *s.fires]:
                j.cancel()
            await asyncio.gather(*jobs, *s.fires, return_exceptions=True)
        return s.why

    async def wait(s, job, limit):
        t = s.now()
        while not job.done() and s.now() - t < (s.quick or limit):
            await s.nap(.2)

    async def finish(s):
        """把没存的回执、没发的登记一次交代清楚，再放开写入权。"""
        if s.why == 'broken':
            return
        ev, new = s.unsaved
        for i in s.N:
            for m in s.models:
                s.giveback(i, m, '交班，确证没发', move=False)
        for e in new:                   # 这批登记没得到确认，一定没发过；登记和撤回一起补上，账上看得见
            s.put(['R', e[1], '没确认，确证没发'], move=False)
        if s.why in ('done', 'budget', 'patience'):
            s.put(['X', s.why, s.now(), s.cfg['run']])
        s.note('交班', [s.why, dict(s.count), s.peak, round(s.idle)])
        ev, s.out, s.seen = ev + new + s.out, [], None
        t = s.now()
        limit = s.quick or max(300, s.until + s.cfg['last_call'] - t)
        late = s.why == 'fenced'
        if not late and await s.mail(s.store.pack(ev), lambda: s.now() - t > limit, is_open=False):
            return s.absorb()
        if s.why == 'fenced':           # 只补交自己登记过的结果，不碰别人的写入权和冷却状态
            ev = [e for e in ev if e[0] in 'IDFURN']
            await s.mail(s.store.pack(ev, late=True), lambda: s.now() - t > limit)
