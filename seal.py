"""加密和打包。公开仓库里只会出现这里封好的密文。"""
import hashlib, json, os, zlib
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def enc(x):
    """统一的字节写法。请求体也用它，和第十五轮小试发出的格式一致。"""
    return json.dumps(x, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(',', ':')).encode()


def sha(b):
    return hashlib.sha256(b).hexdigest()


def box(key, label, obj, level=6):
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, zlib.compress(enc(obj), level), label.encode())


def unbox(key, label, raw):
    return json.loads(zlib.decompress(AESGCM(key).decrypt(raw[:12], raw[12:], label.encode())))


def _kek(secret, salt, tag, slot):
    info = f'metro/r16/{tag}/{slot}'.encode()
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(secret.encode())


def wrap(secret, key, tag, slot):
    """用现有的平台钥匙包住数据密钥，不新增 Secrets，也不在本机留明文密钥。"""
    salt, nonce = os.urandom(32), os.urandom(12)
    return (salt + nonce + AESGCM(_kek(secret, salt, tag, slot)).encrypt(nonce, key, b'key')).hex()


def unwrap(secret, blob, tag, slot):
    b = bytes.fromhex(blob)
    return AESGCM(_kek(secret, b[:32], tag, slot)).decrypt(b[32:44], b[44:], b'key')


def open_keys(secrets, wraps, tag):
    """返回（数据密钥，可用的槽）。某把钥匙缺失、写错槽或重复，只停那个槽。"""
    key, good = None, []
    for i, s in enumerate(secrets):
        if not s or s in [secrets[j] for j in good]:
            continue
        try:
            k = unwrap(s, wraps[i], tag, i)
        except Exception:
            continue
        if key is None:
            key = k
        if k == key:
            good.append(i)
    return key, good
