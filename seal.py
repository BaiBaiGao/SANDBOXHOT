"""加密和打包。公开仓库里只会出现这里封好的密文。

和第十六轮的区别：本机从头到尾不读平台钥匙。云端用已有的 Secrets 单向推导出一把只存在于内存里的私钥，
只把对应的公钥印出来；本机随机生成数据密钥，用公钥封好放进包里，只有云端拿着原来的 Secrets 才打得开。
"""
import hashlib, json, os, zlib
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

SALT = b'metro/r18/x25519/v1'


def enc(x):
    """统一的字节写法。请求体也用它，和第十五、十六轮发出的格式一致。"""
    return json.dumps(x, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(',', ':')).encode()


def sha(b):
    return hashlib.sha256(b).hexdigest()


def box(key, label, obj, level=6):
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, zlib.compress(enc(obj), level), label.encode())


def unbox(key, label, raw):
    return json.loads(zlib.decompress(AESGCM(key).decrypt(raw[:12], raw[12:], label.encode())))


def _hkdf(raw, salt, info):
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info.encode()).derive(raw)


def _bytes(pub):
    return pub.public_bytes(Encoding.Raw, PublicFormat.Raw)


def _twin(secret, slot):
    return X25519PrivateKey.from_private_bytes(_hkdf(secret.encode(), SALT, f'slot/{slot}'))


def face(secret, slot):
    """只有云端调用：某个槽的公钥，可以公开。"""
    return _bytes(_twin(secret, slot).public_key()).hex()


def wrap(pub, key, tag, slot):
    """本机调用：用公钥封住数据密钥。"""
    e, nonce = X25519PrivateKey.generate(), os.urandom(12)
    mine = _bytes(e.public_key())
    kek = _hkdf(e.exchange(X25519PublicKey.from_public_bytes(bytes.fromhex(pub))), mine, f'metro/r18/{tag}/{slot}/{pub}')
    return (mine + nonce + AESGCM(kek).encrypt(nonce, key, b'key')).hex()


def unwrap(secret, blob, tag, slot):
    b, me = bytes.fromhex(blob), _twin(secret, slot)
    kek = _hkdf(me.exchange(X25519PublicKey.from_public_bytes(b[:32])), b[:32], f'metro/r18/{tag}/{slot}/{_bytes(me.public_key()).hex()}')
    return AESGCM(kek).decrypt(b[32:44], b[44:], b'key')


def open_keys(secrets, wraps, tag):
    """返回（数据密钥，可用的槽）。某把钥匙缺失、换过或重复，只停那个槽。"""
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
