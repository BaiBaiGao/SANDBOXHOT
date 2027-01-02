def decision(p,b,c):
 import json
 from collections import Counter,defaultdict
 if any(v in (0,1) for v in b.state[:256]):return 'pending',0
 keys=c['quiz34'].copy()
 hits=Counter();fees=defaultdict(list);cost=0
 if b.lack or b.odd:return 'ledger',0
 for k in range(256):
  _,a,m,_,_=p.cfg[k]
  xs=[b.at[i] for i in b.tries.get(k,())]
  good=[x for x in xs if x.code=='D']
  if b.state[k]!=2 or len(good)!=1 or any(x.code=='U' for x in xs):return 'invalid',0
  x=good[0]
  try:t=json.loads(x.raw)['choices'][0]['message']['content'].strip()
  except Exception:return 'format',0
  if not x.cost>0:return 'usage',0
  cost+=x.cost
  if m=='read':hits[a]+=int(t==keys.pop(p.id[k]))
  else:
   if not b.ans[k] or t not in list('ABCDEF'):return 'format',0
   fees[a].append(x.cost)
 if keys or any(hits[a]<22 for a in ('H2','H5A','H5B','H10')):return 'reading',cost
 if len(fees)!=5 or any(len(v)!=32 for v in fees.values()):return 'pairing',cost
 f={a:sum(v)/32*18550 for a,v in fees.items()}
 limits=[cost,f['H0']+f['H2'],f['H5A'],f['H5B'],f['H10'],f['H10']*1560/18550]
 if any(x*1.1>cap for x,cap in zip(limits,[30,760,1030,1030,1940,210])):return 'cost',cost
 return 'pass',cost
