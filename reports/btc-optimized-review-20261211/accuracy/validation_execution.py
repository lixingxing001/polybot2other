"""用每场首次发出的委托检查成交选择效应。撤单只检验方向，绝不虚构盈利。"""
import gzip
import json
from collections import defaultdict
from pathlib import Path
import datetime as dt
import numpy as np

HERE=Path(__file__).resolve().parent
TZ=dt.timezone(dt.timedelta(hours=8))
def summarize(rows):
    n=len(rows)
    return {'markets':n,'correct':sum(x['hit'] for x in rows),'rate':sum(x['hit'] for x in rows)/n if n else None}

def group(rows):
    keys=('filled','empty')
    groups={k:[r for r in rows if r['filled']==(k=='filled')] for k in keys}
    daily=defaultdict(lambda:np.zeros(4))
    for x in rows:
        col=0 if x['filled'] else 2
        daily[x['day']][col:col+2]+=[x['hit'],1]
    rng=np.random.RandomState(7428)
    days=np.array(list(daily.values()))
    resamples=days[rng.randint(0,len(days),size=(5000,len(days)))].sum(axis=1)
    samples=resamples[(resamples[:,1]>0)&(resamples[:,3]>0)]
    gap=samples[:,2]/samples[:,3]-samples[:,0]/samples[:,1]
    counts_by_strata=defaultdict(list)
    for r in rows:
        counts_by_strata[r['day'],r['side'],(r['ask']<.6,r['ask']<.65,r['ask']<.7),r['age']<60].append(r)
    standardized=weight=0
    for sub in counts_by_strata.values():
        rates=[summarize([r for r in sub if r['filled']==f]) for f in (True,False)]
        if all(rr['markets'] for rr in rates):
            standardized+=len(sub)*(rates[1]['rate']-rates[0]['rate']);weight+=len(sub)
    return {'all':summarize(rows),**{k:summarize(groups[k]) for k in keys},
        'empty_minus_filled_day_95':np.quantile(gap,[.025,.975]).tolist() if len(gap) else None,
        'day_direction_price_time_adjusted':standardized/weight if weight else None,'matched_n':weight}

def load(ds):
    phases={p['order_id']:p['payload'] for p in ds['order_phases']}
    seen={}; history=defaultdict(list); fills=[]
    for o in sorted(ds['orders'],key=lambda x:x['created_at']):
        p=phases[o['id']]
        if isinstance(p,str):
            p=json.loads(p)
        r=dict(side=o['side'],ask=p['signal']['entry_price'],age=o['created_at']-o['started_at'],
            at=o['created_at'],m=o['round_id'],filled=bool(o['trade_id']),day=str(dt.datetime.fromtimestamp(o['created_at'],TZ).date()),
            hit=o['side']==o['outcome'])
        assert o['outcome'] in ('Up','Down')
        seen.setdefault(r['m'],r)
        prior=history[r['m']]
        if r['filled'] and not any(q['filled'] for q in prior):
            r['prior']=len(prior)
            r['switch']=any(q['side']!=r['side'] for q in prior)
            fills.append(r)
        prior.append(r)
    return list(seen.values()),fills

if __name__=='__main__':
    d=HERE.parent;cur=json.load(gzip.open(d/'ledger.json.gz'));leg=json.load(gzip.open(d/'legacy.json.gz'))
    ca,cf=load(cur);oa,of=load(leg['epochs'][-1])
    cut=leg['production_epoch_starts_at']
    out={}
    slices={'old':([r for r in oa if r['at']<cut],[r for r in of if r['at']<cut]),'current':(ca,cf)}
    for name,fn in [('training',lambda r:r['day']<'2026-11-24'),('validation',lambda r:'2026-11-24'<=r['day']<'2026-12-06'),('holdout',lambda r:r['day']>='2026-12-06')]:
        slices[name]=([r for r in ca if fn(r)],[r for r in cf if fn(r)])
    for name,(orders,first_fills) in slices.items():
        sub=group(orders)
        sub['first_fill_prior']={g:summarize([r for r in first_fills if p(r)]) for g,p in
            [('none',lambda r:r['prior']==0),('one',lambda r:r['prior']==1),('at_least_two',lambda r:r['prior']>=2),
             ('opposite',lambda r:r['switch']),('same_only',lambda r:r['prior'] and not r['switch'])]}
        out[name]=sub
        print(name,sub)
    (HERE/'validation_execution.json').write_text(json.dumps(out,indent=2))
