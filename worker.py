import sys, os, subprocess, json, zipfile
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
import runner as r
import time, hmac, base64, lzma

import http.client
import ssl
import select
import urllib.parse
import urllib.error
import io

class Transport:
    def __init__(self,key):
        self.target=urllib.parse.urlsplit(r.url)
        assert self.target.scheme=="https" and self.target.hostname=="agi.tongji.edu.cn"
        self.key=key
        self.context=ssl.create_default_context()
        self.conn=None

    def close(self):
        if self.conn:
            self.conn.close()
            self.conn=None

    def send(self,body,rid):
        sock=self.conn.sock if self.conn else None
        reused=sock is not None and not sock.pending() and not select.select([sock],[],[],0)[0]
        if not reused:
            self.close()
            self.conn=http.client.HTTPSConnection(self.target.hostname,timeout=120,context=self.context)
        headers={"Authorization":"Bearer "+self.key,"Content-Type":"application/json","X-Request-ID":rid,
                 "User-Agent":"Python-urllib/"+r.urllib.request.__version__}
        try:
            self.conn.request("POST",self.target.path,body,headers)
            response=self.conn.getresponse()
            raw=response.read()
            if response.status!=200:
                raise urllib.error.HTTPError(r.url,response.status,response.reason,response.headers,io.BytesIO(raw))
            meta=r.headers(response.headers)
            meta["connection_reused"]=reused
            return raw,meta
        except BaseException:
            self.close()
            raise

def inputs(slot):
    ref = json.loads(Path("block.json").read_bytes())[slot]
    assert os.environ["GITHUB_RUN_ATTEMPT"]=="1"
    assert os.environ["GITHUB_REF"]=="refs/heads/"+ref["branch"]
    for name,digest in ref["hashes"].items():
        assert r.digest(Path(name).read_bytes())==digest
    data = base64.b64decode("".join(os.environ["S"+slot+"P"+str(i)] for i in range(ref["parts"])),validate=True)
    assert r.digest(data)==ref["digest"]
    a=json.loads(lzma.decompress(data))
    key=os.environ["S"+slot+"KEY"]
    assert a["slot"]==int(slot) and a["branch"]==ref["branch"] and a["freeze"]==ref["freeze"]
    assert a["prior"] and time.time()<a["deadline"]
    assert hmac.compare_digest(hmac.digest(a["salt"].encode(),key.encode(),"sha256").hex(),a["owner"])
    jobs=[]
    for k,m,p,b,body in a.pop("jobs"):
        assert body["model"]==m and m in r.models and body["reasoning_effort"]=="none"
        jobs.append((dict(key=k,body=body,card=json.loads(body["messages"][1]["content"])),m,p,b))
    assert 0<len(jobs)==a["count"]<=333 and a["offset"]+len(jobs)<=a["total"]
    assert a["cap"]==a["total"]+a["total"]//50
    return a,jobs,key

class GuardedJobs(list):
    def __iter__(self):
        for job in super().__iter__():
            if Path("halt").exists():
                break
            yield job

def child(slot):
    from cloud_trial import seal
    a,jobs,key=inputs(slot)
    os.environ["TONGJI_API_KEY"]=key
    ledger=Path(slot+".db")
    ledger.touch(exist_ok=False)
    db=r.sqlite3.connect(ledger)
    r.setup(db,a["sig"],a["owner"])
    def save():
        tmp=Path(slot+".tmp")
        with tmp.open("wb") as stream:
            stream.write(seal(ledger.read_bytes(),a))
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(slot+".enc")
    transport=Transport(key)
    def call(body,rid):
        save()
        if Path("halt").exists() or time.time()>=a["deadline"]:
            raise RuntimeError("stopped before send")
        return transport.send(body,rid)
    try:
        assert r.run(db,GuardedJobs(jobs),call,len(jobs),"main",key,expires=a["deadline"])==len(jobs)
    finally:
        transport.close()
        save()
        db.close()

def main():
    if sys.argv[1]=="child":
        try:
            child(sys.argv[2])
        except RuntimeError as err:
            # A response-level parse failure ends this slot only. Parent still
            # seals all three receipts and signals failure for local reconciliation.
            if not str(err).startswith(("invalid paused ","long_output paused ","truncated paused ")):
                Path("halt").touch()
            raise
        except BaseException:
            Path("halt").touch()
            raise
        return
    slots=list(json.loads(Path("block.json").read_bytes()))
    owners=[inputs(s)[0]["owner"] for s in slots]
    assert 1<=len(set(owners))==len(slots)<=3
    if sys.argv[1]=="verify":
        return
    assert sys.argv[1]=="run"
    processes=[]
    try:
        for slot in slots:
            env={k:v for k,v in os.environ.items() if k.startswith("S"+slot) or k in ("PATH","GITHUB_REF","GITHUB_RUN_ATTEMPT","SYSTEMROOT","TEMP","TMP")}
            processes.append(subprocess.Popen([sys.executable,"-B","-I",__file__,"child",slot],env=env))
    except BaseException:
        Path("halt").touch()
        raise
    finally:
        codes=[proc.wait() for proc in processes]
        with zipfile.ZipFile("trial.enc","x") as archive:
            for slot in slots:
                if Path(slot+".enc").exists():
                    archive.write(slot+".enc")
    assert not any(codes)
if __name__=="__main__":
    main()
