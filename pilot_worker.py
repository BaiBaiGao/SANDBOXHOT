"""One-off encrypted pilot. Never retries a model request."""
import os,sys,json,hashlib,hmac,ssl,time,http.client,uuid,zlib
from pathlib import Path
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from contract import digest,parse
def enc(x):return json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
def derive(k,salt):
    return HKDF(algorithm=hashes.SHA256(),length=32,salt=salt,info=b'metro/v15/one-off/input').derive(k.encode())
def bind(k,salt):return hmac.digest(k.encode(),salt+b'/metro/v15/account','sha256').hex()
def unpack(blob,keys,branch):
    salt=blob[:32]
    pack=json.loads(zlib.decompress(AESGCM(derive(keys[0],salt)).decrypt(blob[32:44],blob[44:],branch.encode())))
    active=[]
    for i,k in enumerate(keys):
        if k and hmac.compare_digest(bind(k,salt),pack['bindings'][i]):active.append(i)
    assert active in [[0,1,2],[0,1,2,3]] and len(set(keys[i] for i in active))==len(active)
    jobs=pack['jobs'];assert len(jobs)==len({j['id'] for j in jobs})==20
    assert len({digest(j['body']) for j in jobs})==20
    for j in jobs:
        b=j['body']
        assert set(b)=={'model','temperature','max_tokens','reasoning_effort','messages'}
        assert b['model'] in ('DeepSeek-V4.1-Flash','Qwen4-35B-A3B') and b['temperature'] in (.2,.8) and b['max_tokens']==16 and b['reasoning_effort']=='none'
        assert [x['role'] for x in b['messages']]==['system','user'] and len(enc(b))<3000
        assert j['id']=='pilot-'+digest(b) and j['slot'] in range(4)
    assert time.time()<pack['expires']
    return pack,active
def charge(b,u):
    a,c=(20,80) if b['model'].startswith('DeepSeek') else (60,240)
    return (a*u['prompt_tokens']+c*u['completion_tokens'])/1e6
def execute(pack,active,keys,invoke,save):
    seen=set();spent=0.;fallback=0
    for j in pack['jobs']:
        i=j['slot'];b=j['body']
        if i not in active:
            i=active[fallback%len(active)];fallback+=1
        limit=charge(b,dict(prompt_tokens=len(enc(b))+512,completion_tokens=16))
        if time.time()+90>=pack['expires'] or spent+limit>3.0:return False
        ref=dict(id=j['id'],rid=uuid.uuid4().hex,slot=i,hash=digest(b),at=time.time(),reserved=limit)
        save(dict(ref,status='pending'))
        start=time.monotonic();raw='';headers={};status='network';code=0;cost=None
        try:
            code,raw,headers=invoke(b,keys[i],ref['rid'])
            for k in keys:
                if k:raw=raw.replace(k,'[redacted]')
            if code!=200:status='http'+str(code)
            else:
                status='invalid_json';res=json.loads(raw)
                status,_=parse(b,res,j['decode'])
                if status=='ok':
                    if res['id'] in seen:status='duplicate'
                    seen.add(res['id'])
                    cost=charge(b,res['usage'])
                    if cost>limit:status='cost'
        except Exception as e:status='error_'+type(e).__name__
        save(dict(ref,status=status,http=code,seconds=time.monotonic()-start,raw=raw,headers=headers,estimate=cost))
        if status!='ok':return False
        spent+=cost
    return True
def main():
    branch=os.environ['GITHUB_REF_NAME']
    assert os.environ['GITHUB_REPOSITORY']=='BaiBaiGao/SANDBOXHOT' and os.environ['GITHUB_RUN_ATTEMPT']=='1' and os.environ['GITHUB_ACTOR']=='BaiBaiGao'
    keys=[os.getenv('K'+str(i),'') for i in range(4)]
    p,active=unpack(Path('input.enc').read_bytes(),keys,branch)
    if sys.argv[1]=='verify':return
    assert sys.argv[1]=='send'
    cipher=AESGCM(bytes.fromhex(p['output']))
    with open('trial.enc','xb') as fp:
        def save(row):
            nonce=os.urandom(12)
            data=nonce+cipher.encrypt(nonce,enc(row),branch.encode())
            fp.write(len(data).to_bytes(4,'big')+data);fp.flush();os.fsync(fp.fileno())
        def invoke(b,k,rid):
            conn=http.client.HTTPSConnection('agi.tongji.edu.cn',timeout=70,context=ssl.create_default_context())
            try:
                conn.request('POST','/v1/chat/completions',enc(b),{'Content-Type':'application/json','Authorization':'Bearer '+k,'X-Request-ID':rid})
                r=conn.getresponse()
                h={x.lower():y[:150] for x,y in r.getheaders() if x.lower() in ['x-request-id','x-cost','x-usage-cost','x-credits-used','x-ratelimit-remaining-requests','retry-after']}
                return r.status,r.read(131072).decode(errors='replace'),h
            finally:conn.close()
        if not execute(p,active,keys,invoke,save):sys.exit(2)
if __name__=='__main__':main()
