"""任务包：封存、拆包、核对指纹，再把每道题变成要发的字节。公开仓库里只有密文。"""
import zlib, hashlib, json, lzma, os, sys
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from contract import digest, parse
from seal import enc, sha

FIELDS = ('id', 'stage', 'cfg', 'body', 'decode', 'slot', 'parent')
SIZE = 1024


def seal_part(key, tag, n, rows):
    raw = lzma.compress('\n'.join(json.dumps([x[f] for f in FIELDS], ensure_ascii=False, separators=(',', ':')) for x in rows).encode(), preset=6)
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, raw, f'{tag}/part/{n}'.encode())


def open_part(key, tag, n, blob):
    raw = lzma.decompress(AESGCM(key).decrypt(blob[:12], blob[12:], f'{tag}/part/{n}'.encode()))
    return [dict(zip(FIELDS, json.loads(line))) for line in raw.decode().split('\n')]


class Plan:
    """rows 依次给出每道题，顺序就是题号 k。need: 有条件的题 k -> [前一步题号, 需要的回答]。"""

    def __init__(p, rows, need, prices, seed, want=None):
        h, ids, same = hashlib.sha256(), set(), {}
        p.need = {int(k): tuple(v) for k, v in need.items()}
        p.id, p.stage, p.cfg, p.decode, p.slot, p.model, p.hold, p.key, p.data = [], [], [], [], [], [], [], [], []
        for x in rows:
            if x['id'] != digest(x['cfg']) or x['id'] in ids or x['id'].startswith('pilot'):
                raise ValueError('任务编号不对或重复')
            ids.add(x['id'])
            h.update(digest(x).encode())
            b = x['body']
            a, c = prices[b['model']]
            chars = sum(len(m['content'].encode('utf-8')) for m in b['messages'])
            p.id.append(x['id'])
            p.stage.append(sys.intern(x['stage']))
            p.cfg.append(tuple(x['cfg']))
            p.decode.append(same.setdefault(json.dumps(x['decode'], ensure_ascii=False), x['decode']))
            p.slot.append(x['slot'])
            p.model.append(sys.intern(b['model']))
            p.hold.append(round((a * (chars + 200) + c * b['max_tokens']) / 1e6, 7))     # 逐字节估计输入，再留 200 的余量
            p.key.append(int(hashlib.sha256((seed + x['id']).encode()).hexdigest()[:12], 16))
            p.data.append(p.keep(enc(b)))
        p.n, p.finger, p.prices = len(p.id), h.hexdigest(), prices
        if want and p.finger != want:
            raise ValueError('任务包指纹不符')

    def keep(p, data):
        return zlib.compress(data,1)

    def wire(p, k):
        """真正写到网络上的请求体。"""
        return zlib.decompress(p.data[k])

    def sha(p, k):
        return sha(p.wire(k))

    def read(p, k, raw):
        """返回（状态，答案，[输入, 输出, 缓存] 用量，是不是根本不像一次回答）。判定完全用冻结的 contract.parse。"""
        try:
            r = json.loads(raw)
        except (ValueError, TypeError):
            return 'malformed', None, None, True
        status, ans = parse(json.loads(p.wire(k)), r, p.decode[k])
        use = None
        if isinstance(r, dict) and isinstance(r.get('usage'), dict):
            u = r['usage']
            a, c = u.get('prompt_tokens'), u.get('completion_tokens')
            if type(a) == int and type(c) == int and a >= 0 and c >= 0:
                use = [a, c, (u.get('prompt_tokens_details') or {}).get('cached_tokens') or 0]
        return status, ans, use, not (isinstance(r, dict) and isinstance(r.get('choices'), list) and r['choices'])

    def price(p, k, use):
        if not use:
            return None
        a, c = p.prices[p.model[k]]
        return (a * use[0] + c * use[1]) / 1e6
