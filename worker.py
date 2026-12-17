"""Isolated GitHub runner. No connection before validating approval and HMAC."""
import sys,os,time,hmac,base64,lzma,json,sqlite3,hashlib
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
import runner as r
def unpack(env):
 assert __debug__ and env['GITHUB_RUN_ATTEMPT']=='1'
 ref=json.loads(Path('block.json').read_bytes())
 assert env['GITHUB_REF']=='refs/heads/'+ref['branch']
 for f,h in ref['hashes'].items():assert r.digest(Path(f).read_bytes())==h
 blob=base64.b64decode(''.join(env['PART'+str(i)] for i in range(ref['parts'])),validate=True)
 assert r.digest(blob)==ref['digest']
 a=json.loads(lzma.decompress(blob));key=env['TONGJI_API_KEY']
 assert a['branch']==ref['branch'] and time.time()<a['deadline'] and a['prior'] and a['freeze']==ref['freeze']
 assert hmac.compare_digest(hmac.digest(a['salt'].encode(),key.encode(),'sha256').hex(),a['owner'])
 jobs=[]
 for k,m,p,b,body in a.pop('jobs'):
  assert body['model']==m and m in r.models and body['reasoning_effort']=='none'
  jobs.append((dict(key=k,body=body,card=json.loads(body['messages'][1]['content'])),m,p,b))
 assert 0<len(jobs)==a['count']<=1000 and a['offset']+a['count']<=a['total']<=a['cap']
 assert a['cap']==a['total']+a['total']//50
 return a,jobs,key
def execute(a,jobs,key,call,out):
 from cloud_trial import seal
 ledger=out.with_suffix('.db');ledger.touch(exist_ok=False);db=sqlite3.connect(ledger);r.setup(db,a['sig'],a['owner'])
 def save():
  data=seal(ledger.read_bytes(),a)
  tmp=out.with_suffix('.tmp')
  with tmp.open('wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
  os.replace(tmp,out)
 def guarded(body,rid):
  save()
  if time.time()>=a['deadline']:raise TimeoutError()
  return call(body,rid)
 try:
  used=r.run(db,jobs,guarded,len(jobs),'main',key,expires=a['deadline'])
  assert used==len(jobs)
 finally:save();db.close()
if __name__=='__main__':
 a,jobs,key=unpack(os.environ)
 if sys.argv[1]=='run':execute(a,jobs,key,r.api,Path('trial.enc'))
