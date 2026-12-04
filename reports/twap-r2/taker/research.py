"""Walk-forward calibration of market-conditioned TWAP probabilities with real paper execution."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import hashlib
import json
from math import exp
from pathlib import Path
import pickle

import numpy as np

from features import logit
from polybot2other.twap_ledger import SCALE, TwapLedger
from prepare import CUT
from replay_twap import BEIJING, book_from_row

HERE=Path(__file__).resolve().parent
ARMS=('A','B','C')
RIDGE=np.array([30.,12.,12.,12.,12.])
MIN_TRAIN=96
HOURS6=21_600_000


def logistic(x):
    return 1/(1+exp(-x))


def fit(learned):
    fitted={}
    for name in ('A','B'):
        samples=[(rows[name],y) for rows,y in learned if rows[name]]
        if len(samples)<MIN_TRAIN:
            fitted[name]=None
            continue
        all_rows=[];labels=[];weights=[]
        for rows, y in samples:
            for q,x in rows.values():
                all_rows.append((logit(q),*x)); labels.append(y);weights.append(1/len(rows))
        matrix=np.array(all_rows); offset,X=matrix[:,0],matrix[:,1:]
        y=np.array(labels);w=np.array(weights)
        beta=np.zeros(X.shape[1]); ridge=RIDGE[:len(beta)]
        for _ in range(20):
            p=1/(1+np.exp(-np.clip(offset+X@beta,-30,30)))
            gradient=X.T@(w*(p-y))+ridge*beta
            hessian=X.T@((w*p*(1-p))[:,None]*X)+np.diag(ridge)
            update=np.linalg.solve(hessian,gradient)
            beta-=update
            if np.max(np.abs(update))<1e-9:break
        fitted[name]={'beta':beta.tolist(),'markets':len(samples),'observations':len(y)}
    return fitted


def stats(ledger,end):
    snap=ledger.snapshot(end)
    equity=peak=dd=0
    daily=defaultdict(lambda:Counter(entries=0,realized=0))
    for r in ledger.db.execute('SELECT slug,action,pnl FROM trades ORDER BY id'):
        pl=r['pnl'] or 0
        equity+=pl;peak=max(peak,equity);dd=max(dd,peak-equity)
        day=datetime.fromtimestamp(int(r['slug'].split('-')[-1]),BEIJING).strftime('%m-%d')
        daily[day]['realized']+=pl
        daily[day]['entries']+=int(r['action']=='BUY')
    daily={k:{**v,'realized':v['realized']/SCALE} for k,v in sorted(daily.items())}
    return {**snap['account'],'daily':daily,'drawdown':dd/SCALE,'open':len(snap['positions'])}


def strategy_probability(arm,fitted,q,x,extended,remaining,holding):
    model='A' if arm=='A' else 'B'
    row=x if model=='A' else extended
    if row is None or not fitted or not fitted.get(model):
        return None
    beta=fitted[model]['beta']
    p=logistic(logit(q)+sum(a*b for a,b in zip(beta,row,strict=True)))
    if arm=='C' and not holding and (not 20<=remaining*60<=120 or row[2]*(p-q)<=0):
        return None
    return p


def run(cache, arms, frozen=None):
    with cache.open('rb') as f:markets,labels,records=pickle.load(f)
    models=frozen
    training=frozen is None
    books={arm:TwapLedger(':memory:') for arm in arms}
    evidence=defaultdict(lambda:{'A':{},'B':{}})
    learned=[];last_block=None;fit_log=[]
    samples=[(r[0],0,r[1],r) for r in records]
    timeline=sorted(samples+labels,key=lambda event:event[:3])
    last_at=0
    try:
        for at,kind,slug,payload in timeline:
            m=markets[slug];last_at=at
            if kind:
                if training:
                    rows=evidence.pop(slug,None)
                    if rows and payload in ('Up','Down'):
                        learned.append((rows,int(payload=='Up')))
                for ledger in books.values():ledger.settle(m,payload,at)
                continue
            _,_,q,features,ext,stamp,remaining,pair=payload
            if training:
                if at//HOURS6!=last_block:
                    models=fit(learned)
                    last_block=at//HOURS6
                    fit_log.append(dict(at_ms=at,eligible=len(learned),models=models))
                bucket=(at-m['start']*1000)//30000
                row=evidence[slug]
                if features is not None:row['A'].setdefault(bucket,(q,features))
                if ext is not None:row['B'].setdefault(bucket,(q,ext))
            raw={m[side]:book_from_row(b) for side,b in zip(('up','down'),pair)}
            for arm,ledger in books.items():
                held=False
                if arm=='C':
                    r=ledger.db.execute('SELECT shares FROM rounds WHERE slug=?',(slug,)).fetchone()
                    held=bool(r and r['shares'])
                p=strategy_probability(arm,models,q,features,ext,remaining,held)
                ledger.observe(m,raw,{'p_up':p,'as_of_ms':stamp} if p is not None else {'reason':'校准证据或入场条件不足'},at)
        return {arm:stats(ledger,last_at) for arm,ledger in books.items()},fit(learned) if training else frozen,fit_log
    finally:
        for ledger in books.values():ledger.close()


def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('window',choices=['dev','validation'])
    parser.add_argument('cache',type=Path);args=parser.parse_args()
    protocol_digest=digest(HERE/'protocol.md')
    lockfile=HERE/'lock.json'
    if args.window=='dev':
        scores,models,fit_log=run(args.cache,ARMS)
        eligible=[a for a in ARMS if scores[a]['entries']>=30 and scores[a]['realized']>0]
        selected=max(eligible,key=lambda a:scores[a]['realized']) if eligible else None
        result={'window':'dev','protocol_sha256':protocol_digest,'scores':scores,'fits':fit_log}
        lock={'protocol_sha256':protocol_digest,'cutoff_ms':CUT*1000,'selected':selected,'models':models,
              'source_sha256':{p.name:digest(p) for p in [HERE/'features.py',HERE/'prepare.py',HERE/'research.py']}}
        lockfile.write_text(json.dumps(lock,ensure_ascii=False,indent=2)+'\n')
    else:
        lock=json.loads(lockfile.read_text()); selected=lock['selected']
        if lock['protocol_sha256']!=protocol_digest or not selected:
            raise ValueError('No eligible locked strategy')
        for name,sha in lock['source_sha256'].items():
            if digest(HERE/name)!=sha:raise ValueError('Locked implementation changed')
        scores,_,_=run(args.cache,(selected,),lock['models'])
        result={'window':'validation','lock_sha256':digest(lockfile),'selected':selected,'scores':scores}
    (HERE/(args.window+'.json')).write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(scores,ensure_ascii=False,indent=2))
