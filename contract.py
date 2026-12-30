"""题号和首答的判定。云端和本机用同一份，冻结后不改。

spec 说明一道题要什么样的回答：
  code  正好是给定代码之一                {"kind":"code","map":{"A":"go","B":"stay"}}
  json  一个 JSON 对象，若干个数字栏       {"kind":"json","num":{"栏":[下限,上限]},"sum":[[栏...],总数,容差]}
  text  任何非空文字
  logp  只要第一个字的概率（允许因长度截断）{"kind":"logp"}
think=1 表示这道题允许模型先思考。
"""
import hashlib, json, math


def digest(x):
    return hashlib.sha256(json.dumps(x, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(',', ':')).encode()).hexdigest()


def loads(t):
    """取回答里的 JSON 对象。只容忍代码围栏和前后的空白、说明文字，不修改内容。"""
    a, b = t.find('{'), t.rfind('}')
    return json.loads(t[a:b + 1]) if 0 <= a < b else None


def value(t, spec):
    kind = spec['kind']
    if kind == 'code':
        return ('ok', spec['map'][t]) if t in spec['map'] else ('format', None)
    if kind == 'text':
        return ('ok', t[:4000]) if t else ('format', None)
    try:
        o = loads(t)
    except ValueError:
        return 'format', None
    if not isinstance(o, dict):
        return 'format', None
    out = {}
    for k, (lo, hi) in spec.get('num', {}).items():
        v = o.get(k)
        if isinstance(v, str):
            v = v.strip().rstrip('%人')
            try:
                v = float(v)
            except ValueError:
                return 'format', None
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
            return 'format', None
        out[k] = v
    for keys, total, slack in spec.get('sum', ()):
        if abs(sum(out[k] for k in keys) - total) > slack:
            return 'sum', None
    for k in spec.get('text', ()):
        if not isinstance(o.get(k), str):
            return 'format', None
        out[k] = o[k][:500]
    return 'ok', out


def parse(body, res, spec):
    try:
        if res.get('error') or res['model'] != body['model'] or not isinstance(res['id'], str) or not res['id'].strip() or len(res['choices']) != 1:
            return 'metadata', None
        u, c = res['usage'], res['choices'][0]
        m = c['message']
        if not all(type(u[k]) == int and u[k] > 0 for k in ('prompt_tokens', 'completion_tokens', 'total_tokens')) or u['prompt_tokens'] + u['completion_tokens'] != u['total_tokens']:
            return 'usage', None
        if m.get('tool_calls') or m.get('refusal'):
            return 'reasoning', None
        think = any(m.get(k) for k in ('thinking', 'reasoning', 'reasoning_content')) or u.get('reasoning_tokens') or (u.get('completion_tokens_details') or {}).get('reasoning_tokens')
        if think and not spec.get('think'):
            return 'reasoning', None
        if spec['kind'] == 'logp':
            top = c['logprobs']['content'][0]['top_logprobs']
            if not isinstance(top,list) or not top: return 'logp',None
            z={}; raw_mass=0.
            for x in top:
                t=x['token']; lp=float(x['logprob'])
                if not isinstance(t,str) or not math.isfinite(lp) or lp>0:return 'logp',None
                raw_mass+=math.exp(lp)
                if t in z:
                    if t!='' or x.get('bytes')!=[]:return 'logp',None
                    z[t]=min(z[t],lp)
                else:z[t]=lp
            if raw_mass>1.001:return 'mass',None
            if sum(math.exp(x) for t,x in z.items() if t.strip() in tuple('ABCDＡＢＣＤ'))<=.5:return 'mass',None
            return 'ok', {t:round(x,5) for t,x in z.items()}
        if c['finish_reason'] != 'stop':
            return 'truncated', None
        return value(m['content'].strip(' \r\n\t'), spec)
    except (TypeError, KeyError, AttributeError, IndexError, ValueError):
        return 'malformed', None
