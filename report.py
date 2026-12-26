"""自动汇总。每道题只落在一格里，各格加起来必须等于计划数；对不上就直接写“对不上”。"""
import collections, json, time
from ledger import *

COLS = ['计划', '条件未触发', '首发', '首答有效', '首答失效', '重试过', '不清楚', '已隔离', '前序无效无法判定', '剩余']


END = dict(done='每道题都有了归宿，已经收工。', budget='预算用完，已经停下。要接着跑，得写明新的上限。', patience='剩下的题长时间问不到，已经收工，缺口列在加密的汇总里。',
           unfinished='还没做完，班次已经用完，可以接着跑。', cancelled='已经按要求停下，可以接着跑。', broken='账本缺了页，已经停止付费。先把这个分支恢复原样，再接着跑。',
           handover='正在换班，几分钟后接着跑。', swap='正在换机器，几分钟后接着跑。', fenced='正在换机器，几分钟后接着跑。')


def page(d):
    """公开分支上给手机看的一页：和 progress.json 同一份内容，换成大白话。没有题目、答案和分项数字。"""
    say = [f"# 完成 {d['pct']}%", '']
    if d.get('演练'):
        say.append('免费演练' + d['演练'])
    elif d.get('end'):
        say.append(END.get(d['end'], END['handover']) + ('有些题没拿到能用的回答，明细在加密的汇总里。' if d['end'] == 'done' and d.get('complete') is False else ''))
    else:
        eta = d.get('hours_left')
        say.append((f"最近每分钟拿到 {d['per_min']} 条回答" + (f'，大概还要 {eta[0]} 到 {eta[1]} 小时' if eta else '') if d.get('per_min') else '这会儿没有新回答') + '。'
                   + ('校园网连着。' if d.get('up') else '校园网没连着，程序会自己重连。'))
    t = time.gmtime(d['at'] + 8 * 3600)     # 自己拼，不用 strftime：格式串里有中文时，它在有些系统上会报错
    return '\n'.join([*say, '', f'更新于 {t.tm_mon} 月 {t.tm_mday} 日 {t.tm_hour:02d}:{t.tm_min:02d}（北京时间）。跑着的时候大约一分钟更新一次。', ''])


def public(d):
    return {'progress.json': json.dumps(d).encode(), 'README.md': page(d).encode()}


def cells(b, k):
    s, g, xs = b.state[k], b.gate(k), [b.at[r] for r in b.tries.get(k, ())]
    went = [x for x in xs if x.code != 'R']
    one = dict(计划=1, 首发=int(bool(went) and s != REG or any(x.code != 'I' for x in went)), 重试过=int(len(went) > 1))
    if s == OK:
        one['首答有效'] = 1
    elif s == BAD:
        one['首答失效'] = 1
    elif s == UNK:
        one['不清楚'] = 1
    elif s == ISO:
        one['已隔离'] = 1
    elif s == IDLE and g == 'end':
        one['条件未触发'] = 1
    elif s == IDLE and g == 'block':
        one['前序无效无法判定'] = 1
    else:
        one['剩余'] = 1
    return one


def table(p, b, label):
    out = collections.defaultdict(collections.Counter)
    for k in range(p.n):
        out[label(k)].update(cells(b, k))
    return {str(g): {c: v.get(c, 0) for c in COLS} for g, v in sorted(out.items(), key=lambda x: str(x[0]))}


def closed(t):
    """唯一归宿：六种结局加剩余，必须正好等于计划数。"""
    return all(v['计划'] == sum(v[c] for c in ('条件未触发', '首答有效', '首答失效', '不清楚', '已隔离', '前序无效无法判定', '剩余')) for v in t.values())


def report(p, b, now, caps=None):
    each = {n: table(p, b, f) for n, f in dict(合计=lambda k: '全部', 按阶段=lambda k: p.stage[k], 按模型=lambda k: p.model[k], 按账户槽=lambda k: p.slot[k]).items()}
    bad = collections.Counter(b.kind.get(k) for k in range(p.n) if b.state[k] == BAD)
    tries = list(b.at.values())
    lands = sorted(x.t0 + x.sec for x in tries if x.code == 'D')
    span = lambda a: sum(t > lands[-1] - a for t in lands) / a * 60 if lands else 0
    left = b.left()
    must, may = left['open'] + left['reg'], left['open'] + left['reg'] + left['wait']
    fast, slow = max(span(600), span(3600)), min(span(600), span(3600))
    hours = collections.Counter(int((t - lands[0]) // 3600) for t in lands)
    secs = sorted(x.sec for x in tries if x.code == 'D')
    at = lambda q: round(secs[min(len(secs) - 1, int(q * len(secs)))], 2) if secs else None
    gone = {w: [p.id[k] for k in range(p.n) if b.state[k] == s] for w, s in (('不清楚', UNK), ('已隔离', ISO))}
    gone['没发完'] = [p.id[k] for k in range(p.n) if b.state[k] in (IDLE, REG) and b.gate(k) == 'open']
    gone['前序无效无法判定'] = [p.id[k] for k in range(p.n) if b.state[k] == IDLE and b.gate(k) == 'block']
    whole = b.closed is not None and b.closed[0] == 'done' and not any(gone.values()) and not bad and not b.lack and not b.odd
    return dict(
        时间=int(now), 收尾=b.closed, 每题归宿唯一=all(map(closed, each.values())),
        数据齐全=whole, 还差=dict({k: len(v) for k, v in gone.items()}, 首答失效=sum(bad.values())),
        **each, 首答失效原因=dict(bad), 尝试次数=len(tries),
        尝试结局=dict(collections.Counter(dict(D='拿到回答', F='明确没推理 ' + str(x.why), U='不清楚 ' + str(x.why), R='撤回，确证没发', I='已登记')[x.code] for x in tries)),
        费用=dict(按槽估算=[round(x, 4) for x in b.used], 用量不可信按预留计=[round(x, 4) for x in b.vague], 可能扣费仍预留=[round(max(0, x), 4) for x in b.hold],
                  估算合计=round(sum(b.used), 4), 最多可能合计=round(sum(map(b.owed, range(len(b.hold)))), 4), 上限=caps,
                  实扣='平台回执里没有实扣数字，需事后拿平台账单核对'),
        吞吐每分钟=dict(近十分钟=round(span(600), 1), 近一小时=round(span(3600), 1)),
        实际速度=dict(第一条落账=lands and int(lands[0]) or None, 每小时拿到回答=[hours[h] for h in range(max(hours, default=-1) + 1)], 单题秒=dict(P50=at(.5), P95=at(.95), P99=at(.99))),
        预计还要小时=[round(must / fast / 60, 2), round(may / slow / 60 * 1.2, 2)] if fast and slow else None,
        账本缺损=b.lack, 可能多扣费的重复尝试=sum(x.bill or x.code == 'U' for x in tries), 账本异常=b.odd[:200], 异常条数=len(b.odd), 缺口编号=gone)


def text(r):
    """给人看的一页。"""
    t = r['合计']['全部']
    out = [f"**账本缺损：{r['账本缺损'][:5]}。缺的那几页上发过的题，下面会错算成没发；先恢复状态分支，别直接补发。**"] * bool(r['账本缺损'])
    out += [f"收尾：{r['收尾'][0] if r['收尾'] else '还没收尾'}；数据齐全：{'是' if r['数据齐全'] else '否'}；每题归宿唯一：{'是' if r['每题归宿唯一'] else '否，要查'}",
           '；'.join(f'{c} {v}' for c, v in t.items()),
           f"估算费用 {r['费用']['估算合计']}，最多可能 {r['费用']['最多可能合计']}；近十分钟每分钟 {r['吞吐每分钟']['近十分钟']} 条；预计还要 {r['预计还要小时']} 小时",
           f"开跑以来每小时拿到回答 {r['实际速度']['每小时拿到回答']}，单题用时 {r['实际速度']['单题秒']} 秒", '']
    for g in ('按阶段', '按模型', '按账户槽'):
        out += [f'| {g} | ' + ' | '.join(COLS) + ' |', '|---' * (len(COLS) + 1) + '|']
        out += [f'| {n} | ' + ' | '.join(str(v[c]) for c in COLS) + ' |' for n, v in r[g].items()] + ['']
    return '\n'.join(out)
