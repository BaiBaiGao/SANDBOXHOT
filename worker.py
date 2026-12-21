"""Separate low-effort extension. Keep the final choice and usage, discard reasoning fields."""
import os,sys,json,time,uuid,threading,ssl,http.client,hashlib,hmac,base64,lzma
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0,str(Path(__file__).resolve().parent))
import runner
from cloud_trial import seal,canonical
rates={'DeepSeek-V4.1-Flash':(20,80),'Qwen3.8-27B':(60,240),'GLM-5.3':(160,560)}
sha=lambda b:hashlib.sha256(b).hexdigest()
def bound(b):
 i,o=rates[b['model']]
 return round(((len(canonical(b))+256)*i+b['max_tokens']*o)*1.1/1e6,8)
def sanitize(raw):
 z=json.loads(raw)
 c=z['choices'][0]
 return json.dumps(dict(id=z['id'],model=z['model'],usage=z['usage'],choices=[dict(finish_reason=c['finish_reason'],message=dict(content=c['message'].get('content')))]),ensure_ascii=False)
def assess(b,raw,reason=False):
 cap=bound(b)
 try:
  z=json.loads(raw)
  if z['model']!=b['model'] or not z['id']:return 'identity',cap
  u=z['usage'];i,o=rates[b['model']]
  a,c=u['prompt_tokens'],u['completion_tokens']
  assert type(a)==type(c)==int and a>0 and c>=0 and a+c==u['total_tokens']
  h=(u.get('completion_tokens_details') or {}).get('reasoning_tokens') or u.get('reasoning_tokens') or 0
  assert 0<=h<=c<=b['max_tokens']
  cost=(i*a+o*c)/1e6
  if cost>cap:return 'price',cost
  ch=z['choices'][0]
  if ch['finish_reason']!='stop':return 'truncated',cost
  s=runner.unwrap(ch['message']['content'])[0]
  pairs=json.loads(s,object_pairs_hook=lambda x:x)
  if len(pairs)==1 and isinstance(pairs[0],tuple) and pairs[0][0]=='choice' and pairs[0][1] in json.loads(b['messages'][1]['content'])['options']:return 'ok',cost
  return 'invalid',cost
 except Exception:return 'invalid',cap

def load():
 ref=json.loads(Path('block.json').read_bytes())
 assert os.environ['GITHUB_REF']=='refs/heads/'+ref['branch'] and os.environ['GITHUB_RUN_ATTEMPT']=='1'
 for file,d in ref['hashes'].items():assert sha(Path(file).read_bytes())==d
 raw=base64.b64decode(''.join(os.environ['PART'+str(i)] for i in range(ref['parts'])),validate=True)
 assert sha(raw)==ref['digest']
 pack=json.loads(lzma.decompress(raw))
 pack['jobs']=[j[-1] for j in pack['jobs']]
 assert pack['branch']==ref['branch'] and time.time()<pack['deadline']
 for n,owner in pack['owners'].items():
  assert hmac.compare_digest(hmac.digest(pack['salt'].encode(),os.environ['KEY'+n].encode(),'sha256').hex(),owner)
 assert list(pack['owners'])==['1']
 assert len({j['id'] for j in pack['jobs']})==len(pack['jobs'])<=999
 for j in pack['jobs']:
  b=j['body']
  assert b['model'] in rates and (b['max_tokens'],b['reasoning_effort'])==((512,'low') if b['model']=='GLM-5.3' else (64,'none')) and b['temperature']==.7
 return pack
lock=threading.Lock()
def save(pack,event):
 data=seal(canonical(event),pack)
 with lock,open('trial.enc','ab') as f:
  f.write(len(data).to_bytes(4,'big')+data)
  f.flush();os.fsync(f.fileno())
def run(pack,n):
 key=os.environ['KEY'+n]
 conn=None;spent=0.;errors=0;bad=set();allowed=set()
 for j in pack['jobs']:
  if j['slot']!=n:continue
  b=j['body'];m=b['model']
  if m in bad:continue
  if j['phase']!='probe' and m not in allowed:continue
  for attempt in range(1 if j['phase'] in ('probe','reason') else 2):
   if time.time()+100>=pack['deadline'] or spent+bound(b)>pack['limits'][n] or errors>=5:return
   rid=uuid.uuid4().hex
   meta=dict(id=j['id'],rid=rid,slot=n,attempt=attempt,body_sha=sha(canonical(b)))
   save(pack,dict(**meta,status='pending'))
   t=time.monotonic();raw='';cost=bound(b);status='network'
   try:
    if conn is None:conn=http.client.HTTPSConnection('agi.tongji.edu.cn',timeout=75,context=ssl.create_default_context())
    conn.request('POST','/v1/chat/completions',canonical(b),{'Authorization':'Bearer '+key,'Content-Type':'application/json','X-Request-ID':rid})
    resp=conn.getresponse()
    raw=resp.read(65536).decode('utf8','replace').replace(key,'[redacted]')
    if resp.status==200:
     parsed=sanitize(raw)
     if m!='GLM-5.3':
      z=json.loads(raw)
      if (z['usage'].get('completion_tokens_details') or {}).get('reasoning_tokens') or z['usage'].get('reasoning_tokens') or any(z['choices'][0]['message'].get(i) for i in ('reasoning','reasoning_content','thinking')):raise ValueError('extra reasoning')
     raw=parsed;status,cost=assess(b,raw)
    else:status='http'+str(resp.status)
   except Exception as exc:
    raw='';status='network_'+type(exc).__name__
    if conn:conn.close()
    conn=None
   spent+=cost
   save(pack,dict(**meta,status=status,cost=cost,seconds=time.monotonic()-t,raw=raw))
   if status=='ok':
    errors=0;break
   errors+=1
   if status in ('price','http401','http403','http402'):return
   if status in ('identity','http404','http400','unexpected_reasoning','unmetered_reasoning'):
    bad.add(m);break
   if attempt==0:time.sleep(8 if status=='http429' else 1)
  if j['phase']=='probe':
   if status!='ok':bad.add(m)
   else:allowed.add(m)
   errors=0
 if conn:conn.close()
if __name__=='__main__':
 pack=load()
 if sys.argv[1]=='run':
  assert not Path('trial.enc').exists()
  with ThreadPoolExecutor(max_workers=3) as pool:list(pool.map(lambda n:run(pack,n),pack['owners']))
  save(pack,dict(status='final',branch=pack['branch']))
 else:assert sys.argv[1]=='verify'

