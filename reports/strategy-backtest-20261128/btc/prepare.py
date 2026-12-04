"""Project historical reference stops to the same-elapsed-time 48h model.

Input frames are the first complete archived bid and ask in each 5s slot. Return
counts are computed strictly from prior validated rounds, at the recorded
decision time. Emits a small portable stream with the quotes used for replay.
"""
from collections import Counter
import gzip
import json
import math
from pathlib import Path
import sys
import numpy as np
from export import END

def rows(path):
    with gzip.open(path,'rt') as f:
        for line in f:
            yield json.loads(line)

def main(cache, destination):
    base = END - 20*86400
    prices = np.zeros(END-base+1)
    received = np.full(END-base+1, np.inf)
    validations = {}
    for kind,*r in rows(cache/'reference.jsonl.gz'):
        if kind=='v':
            rid,available,_=r
            validations[int(rid.rsplit('-',1)[1])] = available
        elif r[0] % 1000 == 0 and base*1000 <= r[0] < END*1000:
            source,receipt,px = r
            idx = int(source/1000)-base
            prices[idx],received[idx] = px,receipt
    markets,labels,frames = {},{},{}
    reasons=Counter()
    for kind,*r in rows(cache/'frames.jsonl.gz'):
        rid=r[0]
        if kind=='m':
            _,start,end,cond,up,down,target,winner,receipt,source=r
            identity = [rid,int(start),int(end),cond,up,down]
            if rid in markets:
                assert identity == markets[rid]
            markets[rid] = identity
            if winner in ('Up','Down') and source=='polymarket_official' and end <= receipt < END:
                if rid in labels: assert labels[rid][0]==winner
                if rid not in labels or labels[rid][1]>receipt:
                    labels[rid] = [winner,receipt]
        else:
            key=(rid,int(r[1]//5))
            if key not in frames or r[1]<frames[key][1]:
                frames[key]=r
    for rid,cond,up,down,winner,receipt in rows(cache/'labels.jsonl.gz'):
        if rid not in markets or markets[rid][3:6]!=[cond,up,down]:
            continue
        if rid in labels: assert labels[rid][0]==winner
        if rid not in labels or receipt<labels[rid][1]:
            labels[rid]=[winner,receipt]
    starts=np.array(sorted(validations))
    checked=np.array([validations[s] for s in starts])
    keep = (starts>=base) & (starts+300 < END)
    starts,checked=starts[keep],checked[keep]
    crosschecks=0
    with gzip.GzipFile(filename=str(destination),mode='wb',mtime=0) as f:
        def write(x): f.write((json.dumps(x,separators=(',',':'))+'\n').encode())
        for rid,m in sorted(markets.items()):
            write(['m',*m,*labels.get(rid,[None,None])])
        for r in sorted(frames.values(),key=lambda row:row[1]):
            rid,at,target,stamp,ref_receipt,px,books=r
            start=markets[rid][1]
            if not start*1000<=stamp<=at*1000 or start<base or stamp%1000:
                reasons['stamp_or_archive_range']+=1
                continue
            if received[start-base]>at*1000 or abs(prices[start-base]-target)>.01:
                reasons['opening_twap_unavailable_or_mismatch']+=1
                continue
            past=slice(starts.searchsorted(start-48*3600),starts.searchsorted(start))
            opens=starts[past]
            avail=checked[past]
            a=opens+int(stamp/1000)-start-base
            b=opens+300-base
            ok=(avail<=at) & (received[a]<=at*1000) & (received[b]<=at*1000) & (prices[a]>0) & (prices[b]>0)
            n=int(np.sum(ok))
            wins=int(np.sum(px*(prices[b[ok]]/prices[a[ok]]) >= target))
            if n<60:
                reasons['fewer_than_60_returns']+=1
                continue
            if reasons['passed']%2027==0:
                checks=[]
                for s in range(start-48*3600,start,300):
                    ai=s+int(stamp/1000)-start-base
                    bi=s+300-base
                    if not (0<=ai<len(prices) and bi<len(prices) and validations.get(s,math.inf)<=at): continue
                    if min(prices[ai],prices[bi])>0 and max(received[ai],received[bi])<=at*1000:
                        checks.append(px*(prices[bi]/prices[ai])>=target)
                assert (len(checks),sum(checks))==(n,wins)
                crosschecks+=1
            reasons['passed']+=1
            write(['q',rid,math.ceil(at*1000),target,int(stamp),px,n,wins,books])
    return dict(markets=len(markets),official_labels=len(labels),fresh_dual_frames=len(frames),counts=reasons,
                scalar_estimator_crosschecks=crosschecks,verified_reference_rounds=len(starts))

if __name__=='__main__':
    print(json.dumps(main(Path(sys.argv[1]),Path(sys.argv[2])),indent=2))
