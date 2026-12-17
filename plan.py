"""v08c cloud stub imported by the byte-identical frozen v08 runner.py.

It holds no prompts and no cards. Payload bodies arrive in a pack whose digest and frozen
v08 signature are checked by cloud_probe.py before any request is sent. Only the names that
runner.setup/run/api/parse need are defined; encode/digest/url are copied from v08 plan.py.
"""
from pathlib import Path
import hashlib, json, random
from collections import defaultdict, Counter
here = Path(__file__).resolve().parent
base = here
models = ['Qwen4-35B-A3B', 'DeepSeek-V4.1-Flash']
url = 'https://agi.tongji.edu.cn/v1/chat/completions'
def digest(b): return hashlib.sha256(b).hexdigest()
def encode(x): return json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
def payload(t, m, p): return t['body']
