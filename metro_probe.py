import json,hashlib,base64,zlib
from collections import Counter,defaultdict
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
url='https://agi.tongji.edu.cn/v1/chat/completions'
def encode(x):return json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
def digest(b):return hashlib.sha256(b).hexdigest()
def payload(t,m,p):return t['body']

import urllib.request,urllib.error,sqlite3,time,uuid,os,socket,hmac,argparse
class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*args):return None
def headers(h):
 return {k.lower():str(v)[:256] for k,v in (h or {}).items() if k.lower() in ('x-request-id','request-id','retry-after','x-ratelimit-remaining-requests','x-ratelimit-remaining-tokens','x-ratelimit-reset-requests')}
def cap_for(phase,jobs):
 return len(jobs)+({'pilot':0,'trial':len({(m,p) for _,m,p,_ in jobs}),'main':len(jobs)//50}[phase])
def api(body,rid):
 req=urllib.request.Request(url,body,{'Authorization':'Bearer '+os.environ['TONGJI_API_KEY'],'Content-Type':'application/json','X-Request-ID':rid})
 with urllib.request.build_opener(NoRedirect).open(req,timeout=120) as r:return r.read(),headers(r.headers)
def unwrap(text):
 import re
 if not isinstance(text,str):raise ValueError('not text')
 text=text.strip(' \t\r\n')
 fence=re.fullmatch(r'```(?:json)?[ \t]*\r?\n(.+?)\r?\n```',text,re.I|re.S)
 return (fence[1],'fenced') if fence else (text,'bare')
def parse(res,t,m):
 if not isinstance(res,dict):return 'bad_body',None
 if res.get('error') is not None or res.get('object')=='error' or ('code' in res and 'message' in res and 'choices' not in res):return 'api_error',None
 if res.get('model')!=m:return 'wrong_model',None
 try:
  u=res.get('usage') or {}
  if not isinstance(u,dict) or not isinstance(res.get('id'),str) or not res['id'] or not all(type(u.get(k))==int and u[k]>=0 for k in ('prompt_tokens','completion_tokens','total_tokens')) or u['total_tokens']<=0:return 'metadata',None
  c=res['choices'][0]
  if c['finish_reason']!='stop':return 'truncated',None
  if u['completion_tokens']>64:return 'long_output',None
  if c['message'].get('reasoning_content') and not (u.get('completion_tokens_details') or {}).get('reasoning_tokens'):return 'unmetered_reasoning',None
  if (u.get('completion_tokens_details') or {}).get('reasoning_tokens') or u.get('reasoning_tokens') or any(c['message'].get(i) for i in ('reasoning','reasoning_content','thinking')):return 'unexpected_reasoning',None
  if u['prompt_tokens']+u['completion_tokens']!=u['total_tokens']:return 'usage_mismatch',None
  pairs=json.loads(unwrap(c['message']['content'])[0],object_pairs_hook=lambda a:a)
  if len(pairs)==1 and isinstance(pairs[0],tuple) and pairs[0][0]=='choice' and pairs[0][1] in t['card']['options']:return 'ok',pairs[0][1]
 except (KeyError,ValueError,TypeError,IndexError,AttributeError):pass
 return 'invalid',None
def setup(db,sig,identity='offline'):
 db.executescript("""create table if not exists config(id integer primary key,sig,identity,dbid);
 create table if not exists reviews(seq integer primary key,approval unique,note,at);
 create table if not exists events(seq integer primary key,rid,item,model,p,r,status,answer,at,detail);
 create index if not exists job on events(item,model,p,r);
 create index if not exists lookup on events(rid);
 create view if not exists latest as select * from events a where not exists(select 1 from events b where b.rid=a.rid and b.seq>a.seq);""")
 db.execute('insert or ignore into config values(1,?,?,?)',(sig,identity,uuid.uuid4().hex))
 if db.execute('select sig,identity from config').fetchone()!=(sig,identity):raise RuntimeError('wrong shard or owner')
 db.commit()
def log(db,rid,k,status,detail,ans=None):
 db.execute('insert into events values(NULL,?,?,?,?,?,?,?,?,?)',(rid,*k,status,ans,time.time(),json.dumps(detail,ensure_ascii=False)))
 db.commit()
def reconcile(db,rid,note,retry=False):
 row=db.execute('select item,model,p,r,status,detail from latest where rid=?',(rid,)).fetchone()
 if not row or row[4] in ['ok','omit','cleared'] or len(note.strip())<8:raise ValueError('review required')
 if time.time()<json.loads(row[5]).get('until',0):raise RuntimeError('cooldown')
 log(db,rid,row[:4],'cleared' if retry else 'omit',dict(note=note))
def run(db,jobs,call,limit,phase='main',secret='',cap=None,expires=float('inf'),review=None):
 ceiling=cap_for(phase,jobs)
 if cap is not None and cap>ceiling:raise ValueError('cap exceeds protocol')
 used=0;runid=uuid.uuid4().hex
 rows=db.execute('select item,model,p,r,status,detail from latest order by seq').fetchall()
 if any(x[4] not in ('ok','omit','cleared') for x in rows):raise RuntimeError('unresolved attempt')
 history=defaultdict(list)
 for row in rows:history[row[:4]].append(row[4])
 seen={json.loads(x[5])['id'] for x in rows if x[4]=='ok'}
 if phase=='pilot' and any(x[4]!='ok' for x in rows):raise RuntimeError('failed pilot retired; new release required')
 if phase=='trial' and any(v>1 for v in Counter(x[1:3] for x in rows if x[4]!='ok').values()):raise RuntimeError('trial retry allowance exhausted')
 checkpoint=db.execute('select coalesce(max(seq),0) from reviews').fetchone()[0]
 recent=[k!='ok' for k, in db.execute('select status from latest where seq>? order by seq',(checkpoint,))][-200:]
 if len(recent)==200 and sum(recent)>4:
  seq=db.execute('select max(seq) from events').fetchone()[0]
  if not review or review.get('seq')!=seq or len(review.get('note',''))<12 or not review.get('approval'):raise RuntimeError('new review required at '+str(seq))
  db.execute('insert into reviews values(?,?,?,?)',(seq,review['approval'],review['note'],time.time()));db.commit()
  recent=[]
 cap=cap if cap is not None else ceiling
 for t,m,p,r in jobs:
  k=(t['key'],m,p,r)
  if 'ok' in history[k] or 'omit' in history[k] or len(history[k])>=2:continue
  if used>=limit or used+len(rows)>=cap:break
  if len(recent)==200 and sum(recent)>4:raise RuntimeError('failure threshold')
  if time.time()>=expires:raise RuntimeError('approval expired')
  rid=uuid.uuid4().hex;body=encode(payload(t,m,p))
  info=dict(parser=6,version='v08',requested_model=m,prompt=p,run=runid,body_sha=digest(body),id=None)
  log(db,rid,k,'pending',info)
  start=time.monotonic();raw=b'';res={};ans=None;used+=1
  try:
   raw=call(body,rid)
   if isinstance(raw,tuple):raw,info['headers']=raw
   try:res=json.loads(raw)
   except (ValueError,TypeError):res=None
   status,ans=parse(res,t,m)
   if status=='ok':
    info['format']=unwrap(res['choices'][0]['message']['content'])[1]
   info['bare_valid']=status=='ok' and info.get('format')=='bare'
   info['normalized_valid']=status=='ok'
   if isinstance(res,dict):
    info.update({key:res.get(key) for key in ['model','id','usage','created']})
    try:info['finish']=res['choices'][0]['finish_reason']
    except (KeyError,TypeError,IndexError):pass
   if status=='ok':
    if info['id'] in seen:status,ans='duplicate_id',None
    else:seen.add(info['id'])
  except urllib.error.HTTPError as e:
   status='http'+str(e.code);info['headers']=headers(e.headers)
   try:raw=e.read(4096)
   except Exception:pass
   wait=(e.headers or {}).get('Retry-After','')
   info.update(retry_after=wait,until=time.time()+(int(wait) if wait.isdigit() else 300))
  except Exception as e:
   status='unknown_billed';info['exception']=type(e).__name__;info['reason']=str(getattr(e,'reason',e))[:300];raw=getattr(e,'partial',b'')
  info.update(raw_bytes=len(raw),raw_sha=digest(raw),truncated=len(raw)>65536)
  info.update(seconds=time.monotonic()-start,raw=(raw.replace(secret.encode(),b'[REDACTED]') if secret else raw)[:65536].decode('utf8','replace'),possible_charge=True)
  if secret:info=json.loads(json.dumps(info).replace(json.dumps(secret)[1:-1],'[REDACTED]'))
  log(db,rid,k,status,info,ans)
  recent=(recent+[status!='ok'])[-200:]
  if status!='ok':print('valid by model/prompt',dict(Counter(db.execute("select model,p from latest where status='ok'"))),len(seen),'/',len(jobs))
  if status!='ok':raise RuntimeError(status+' paused '+rid)
  if len(recent)==200 and sum(recent)>4:raise RuntimeError('failure threshold')
 if phase!='main':
  ok=Counter(db.execute("select model,p from latest where status='ok'"))
  print('valid by model/prompt',dict(ok),sum(ok.values()),'/',len(jobs))
  if ok!=Counter((m,p) for _,m,p,_ in jobs):raise RuntimeError('incomplete')
 return used

if __name__=='__main__':
 assert os.environ['GITHUB_RUN_ATTEMPT']=='1'
 data=zlib.decompress(base64.b64decode(os.environ['PACK']))
 assert digest(data)=='f14f7210fa104d9c6675286a36017436f5923b2feea179bbd0f79d4cd8a1c9e6'
 jobs=[(dict(key=k,body=b,card=json.loads(b['messages'][1]['content'])),m,p,0) for k,m,p,b in json.loads(data)]
 assert len(jobs)==8
 db=sqlite3.connect('pilot.sqlite')
 setup(db,'30401836c1d71bb7d4c48dda4548157a7e5263069fc390c6510c733245029093','BH-synthetic-only')
 def checked(body,rid):
  assert json.loads(body)['reasoning_effort']=='none'
  reply=api(body,rid)
  return reply
 try:
  run(db,jobs,checked,8,'pilot',os.environ['TONGJI_API_KEY'],8)
 finally:
  db.close()
  nonce=os.urandom(12)
  with open('probe.enc','xb') as f:f.write(nonce+AESGCM(base64.b64decode(os.environ['ENC'])).encrypt(nonce,open('pilot.sqlite','rb').read(),b'v08'))
