"""总账。把事件流还原成每道题唯一的归宿。不联网，不看时钟，也不认识题目内容。

事件是列表，第一个元素是种类：
  I 登记   [I, rid, k, n, slot, hold, sha, t]                       先存进云端才允许发送
  D 首答   [D, rid, t0, sec, status, answer, usage, raw, hdr]       拿到 HTTP 200，不管内容好坏都到此为止
  F 没推理 [F, rid, why, t0, sec, http, raw, bill]                  对方明确没处理，可以在上限内再发原题
  U 不清楚 [U, rid, why, t0, sec, http, raw]                        可能已经推理或扣费，预留不退，无回执至多补一次
  R 撤回   [R, rid, why]                                            确证一个字节都没发出去
  Z 冷却   [Z, scope, until, level, why, t]
  N 备注   [N, what, detail, t]
  X 收尾   [X, why, t, run]      O 重开 [O, run, t]
同一道题的结论只由它名下全部尝试决定，和事件到达的先后无关。
"""
import collections

IDLE, REG, OK, BAD, UNK, ISO = range(6)
WORD = ['idle', 'registered', 'ok', 'bad', 'unknown', 'isolated']
RANK = dict(I=0, U=1, F=2, R=2, D=3)
# 各种“明确没推理”的失败，同一道题最多再试几次；超过就隔离这道题，其他题照常
LIMIT = dict(connect=60, throttle=60, busy=0, auth=24, reject=1)


class Try:
    __slots__ = 'rid k n slot hold sha t code why status ans cost http sec raw t0 bill'.split()

    def __init__(s, rid, k, n, slot, hold, sha, t):
        s.rid, s.k, s.n, s.slot, s.hold, s.sha, s.t = rid, k, n, slot, hold, sha, t
        s.code, s.why, s.status, s.ans, s.cost, s.http, s.sec, s.raw, s.t0, s.bill = 'I', None, None, None, 0., None, None, None, None, False



def exhausted(http,raw):
    import re
    if http==402:return True
    if http not in (400,401,403,429):return False
    s=str(raw or '').lower()
    if 'rate limit' in s or 'per minute' in s or '每分钟' in s:return False
    return bool(re.search(r'insufficient[ _-]?(quota|balance|credits|funds)|quota.{0,30}(exhaust|exceed|deplet)|credit balance.{0,12}low|(?:余额|额度|积分|配额|余量|费用|用量).{0,14}(?:耗尽|不足|用完|已满|上限|超限|为零)|(?:超出|超过|用完).{0,10}(?:额度|配额|积分)|欠费',s))
class Book:
    def reserve(b):
        epochs={str(n[1]) for n in b.notes if n[0]=='reserve-v1'}
        last=[(-1,False)]*4
        spent=0.
        ended=False
        for x in b.at.values():
            if x.rid.split('.')[0] in epochs:
                if x.code=='D':spent+=x.cost
                elif x.code in ('I','U') or x.bill:spent+=x.hold
                if x.why=='auth' or x.rid in b.empty:ended=True
            elif x.code=='D' or x.rid in b.empty:
                last[x.slot]=max(last[x.slot],(x.t0 or x.t,x.code!='D'))
        return all(v for t,v in last),spent,ended

    def __init__(b, n, need, price, slots=4, keep_raw=False):
        """need: 有条件的题 k -> (前一步的题, 需要的回答)。price(k, usage) -> 费用估算或 None。"""
        b.n, b.need, b.price, b.keep = n, need, price, keep_raw
        b.state = bytearray(n)
        b.ans = [None] * n
        b.kind = {}
        b.tries = {}
        b.at = {}; b.empty=set()
        b.hold = [0.] * slots
        b.used = [0.] * slots
        b.vague = [0.] * slots           # 有回答但用量不可信，按预留金额计
        b.odd = []
        b.lack = []                     # 账本缺了哪些页、哪些页解不开；由读账本的一方填
        b.cool = {}
        b.notes = []
        b.closed = None
        b.opened, b.last = None, 0      # 本轮从什么时候开始；最近一次拿到回答是什么时候
        b.kids = collections.defaultdict(list)
        for k, (p, _) in need.items():
            b.kids[p].append(k)

    # ---- 记账
    def apply(b, e):
        """返回结论发生变化的题号，没有变化返回 None。重放同一事件不会重复计数。"""
        c = e[0]
        if c == 'I':
            rid, k = e[1], e[2]
            if rid in b.at:
                return None
            b.at[rid] = Try(*e[1:])
            b.tries.setdefault(k, []).append(rid)
            b.hold[e[4]] += e[5]
            return b.settle(k)
        if c in 'DFUR':
            x = b.at.get(e[1])
            if x is None:
                b.odd.append(['没有登记却有结果', e[1]])
                return None
            if RANK[c] <= RANK[x.code]:
                if c == 'D' and x.raw is not None and b.keep and x.raw != e[7]:
                    b.odd.append(['同一次尝试有两份不同回执，保留先到的', e[1]])
                return None
            if x.code != 'I':
                b.back_out(x)
            if x.code == 'R' and c == 'D':
                b.odd.append(['撤回过的登记又有回答', e[1]])
            x.code = c
            if c == 'D':
                _, _, x.t0, x.sec, x.status, x.ans, usage, raw, _ = e
                x.http = 200
                b.last = max(b.last, x.t0 + x.sec)
                cost = b.price(x.k, usage)
                b.hold[x.slot] -= x.hold
                if cost is None:
                    x.cost = x.hold
                    b.vague[x.slot] += x.hold
                else:
                    x.cost = cost
                    b.used[x.slot] += cost
                x.raw = raw if b.keep else None
            elif c == 'F':
                _, _, x.why, x.t0, x.sec, x.http, raw, x.bill = e
                x.raw = raw if b.keep else None
                if exhausted(x.http,raw):b.empty.add(x.rid)
                if not x.bill:
                    b.hold[x.slot] -= x.hold
            elif c == 'U':
                _, _, x.why, x.t0, x.sec, x.http, raw = e
                x.raw = raw if b.keep else None
            else:
                x.why = e[2]
                b.hold[x.slot] -= x.hold
            return b.settle(x.k)
        if c == 'Z':
            b.cool[e[1]] = e[2:5]
        elif c == 'N':
            b.notes.append(e[1:])
        elif c == 'X':
            b.closed = e[1:]
        elif c == 'O':
            b.closed, b.opened = None, e[2]
        return None

    def back_out(b, x):
        """结论从“不清楚/没推理/撤回”升级成更确定的结论前，先把旧的金额处理退掉。"""
        if (x.code == 'F' and not x.bill) or x.code == 'R':
            b.hold[x.slot] += x.hold

    def settle(b, k):
        xs = [b.at[r] for r in b.tries[k]]
        done = [x for x in xs if x.code == 'D']
        ans = kind = None
        if done:
            x = min(done, key=lambda x: (x.n, x.t, x.rid))
            s = OK if x.status == 'ok' else BAD
            ans, kind = x.ans, x.status
            if len(done) > 1:
                b.odd.append(['同一道题有多份回答，只认最早那次', k])
        elif any(x.code == 'I' for x in xs):
            s = REG
        elif sum(x.code == 'U' for x in xs) >= 2:
            s = UNK
            kind = next(x.why for x in xs if x.code == 'U')
        else:
            many = collections.Counter(x.why for x in xs if x.code == 'F')
            over = [w for w, m in many.items() if m > LIMIT.get(w, 2)]
            s, kind = (ISO, over[0]) if over else (IDLE, None)
        if s == b.state[k] and ans == b.ans[k]:
            return None
        b.state[k], b.ans[k] = s, ans
        if kind is None:
            b.kind.pop(k, None)
        else:
            b.kind[k] = kind
        return k

    # ---- 条件题
    def gate(b, k):
        """open 可以问；wait 前一步还没结果；end 前面已经结束，不触发；block 前一步无效或失联，无法判定。"""
        q = b.need.get(k)
        if q is None:
            return 'open'
        p, want = q
        s = b.state[p]
        if s == OK:
            return 'open' if b.ans[p] == want else 'end'
        if s in (BAD, UNK, ISO):
            return 'block'
        up = b.gate(p)
        return up if up in ('end', 'block') else 'wait'

    def moved(b, k):
        """k 的结论变了以后，哪些后续题的资格要重算（包括隔了几步的）。"""
        out, todo = [], list(b.kids.get(k, ()))
        while todo:
            c = todo.pop()
            out.append(c)
            todo.extend(b.kids.get(c, ()))
        return out

    # ---- 汇总
    def owed(b, i):
        return b.used[i] + b.vague[i] + b.hold[i]

    def where(b, k):
        """每道题唯一的归宿。"""
        s = b.state[k]
        if s == IDLE:
            g = b.gate(k)
            return dict(open='unsent', wait='unsent_wait', end='not_triggered', block='undetermined')[g]
        return WORD[s] if s != BAD else 'bad:' + str(b.kind.get(k))

    def tally(b, label=lambda k: 'all'):
        out = collections.defaultdict(collections.Counter)
        for k in range(b.n):
            out[label(k)][b.where(k)] += 1
        return out

    def left(b):
        """还有多少题可能要发：现在能发的、已登记的、在等前一步的。"""
        c = collections.Counter()
        for k in range(b.n):
            s = b.state[k]
            if s == REG:
                c['reg'] += 1
            elif s == IDLE:
                c[b.gate(k)] += 1
        return c

    def digest_rows(b):
        """用来比较两次运行是否逐题相同：只看结论，不看时间和尝试编号。"""
        return [(k, b.where(k), b.ans[k], b.gate(k)) for k in range(b.n)]
