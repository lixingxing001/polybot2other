"""Fit a market-logit-offset model on fill-conditional point-in-time observations."""
import argparse
from collections import Counter,defaultdict
from decimal import Decimal
import hashlib
import heapq
import json
import math
from pathlib import Path

import numpy as np
from polybot2other.copy_market import fee_for
from polybot2other.tail_market import units,cost
import records
from records import HERE,UNIT,all_records,day_bounds

TRAIN=[f'2026-08-{n}' for n in range(11,14)]
VALID=['2026-08-14','2026-08-15']
TEST=[f'2026-08-{n}' for n in range(16,22)]


def fees(qty_micros,px_micros,rate):
    return fee_for(qty_micros,px_micros,(Decimal(str(rate)),1))


def min_qty(row):
    return max(row['minimum'],math.ceil(100/row['ask']-1e-9)/100)


def sweep(levels,qty,limit,rate,shock=0):
    """FOK with whole-order minimum $1 gross and per-level rounded exchange fee."""
    left=units(qty)
    gross=fee=0
    trades=[]
    for price,capacity in levels:
        px=units(price)+units(shock)
        if px>units(limit):break
        n=min(left,units(capacity))
        if not n:continue
        gross+=cost(px,n)
        fee+=fees(n,px,rate)
        trades.append([n,px])
        left-=n
        if not left:break
    if left or gross<UNIT:return None
    return gross,fee,trades


def order_fill(row,qty,case):
    arrival=row['arrivals'][case]
    if not arrival:return None
    return sweep(arrival['asks'],qty,row['limit'],row['rate'],.01 if case else 0.)


def transform(row):
    mid=row['mid']
    logit=math.log(mid/(1-mid))
    ratio=math.log((row['bid_size']+1)/(row['ask_size']+1))
    return [logit,row['trend'],row['ask']-row['bid'],np.clip(ratio,-6,6),float(row['left']==45),float(row['left']==210)]


def matrix(rows,model):
    x=np.asarray([transform(r) for r in rows])
    offset=x[:,0].copy()
    x=(x-np.asarray(model['center']))/np.asarray(model['scale'])
    return offset,np.column_stack((np.ones(len(rows)),x))


def logistic(z):
    return 1/(1+np.exp(-np.clip(z,-32,32)))


def fit(rows):
    x=np.asarray([transform(r) for r in rows])
    w=weights(rows)
    center=np.average(x,weights=w,axis=0)
    scale=np.sqrt(np.average((x-center)**2,weights=w,axis=0))
    model=dict(center=center.tolist(),scale=np.maximum(scale,1e-6).tolist())
    offset,X=matrix(rows,model)
    y=np.asarray([int(r['winner']=='yes') for r in rows])
    beta=np.zeros(X.shape[1])
    ridge=np.diag([0]+[12]*(len(beta)-1))
    for _ in range(40):
        p=logistic(offset+X@beta)
        grad=X.T@(w*(p-y))+ridge@beta
        H=X.T@(X*(w*p*(1-p))[:,None])+ridge
        step=np.linalg.solve(H,grad)
        beta-=step
        if max(abs(step))<1e-8:break
    return dict(**model,beta=beta.tolist())


def weights(rows):
    counts=Counter(r['slug'] for r in rows)
    return np.asarray([1/counts[r['slug']] for r in rows])


def assign(rows,model):
    if rows:
        base,X=matrix(rows,model)
        for r,p in zip(rows,logistic(base+X@np.asarray(model['beta']))):r['p']=float(p)


def qualifying(rows,case=0,deadline=None):
    return [r for r in rows if r['winner'] in ('yes','no') and r['settled']
            and (deadline is None or r['settled']<deadline)
            and sweep(r['initial'],min_qty(r),r['limit'],r['rate']) is not None
            and order_fill(r,min_qty(r),case) is not None]


def metrics(rows):
    if not rows:return dict(observations=0,markets=0)
    w=weights(rows);y=np.asarray([r['winner']=='yes' for r in rows],dtype=float)
    out=dict(observations=len(rows),markets=len(set(r['slug'] for r in rows)))
    for field in ('mid','p'):
        probs=np.clip(np.asarray([r[field] for r in rows]),1e-8,1-1e-8)
        buckets=[]
        for i in range(10):
            mask=(probs>=i/10)&(probs<(i+1)/10)
            if np.any(mask):
                buckets.append(dict(tenth=i,n=int(sum(mask)),weight=float(sum(w[mask])),
                    mean=float(np.average(probs[mask],weights=w[mask])),win_rate=float(np.average(y[mask],weights=w[mask]))))
        out[field]=dict(brier=float(np.average((probs-y)**2,weights=w)),
            log_loss=float(np.average(-y*np.log(probs)-(1-y)*np.log(1-probs),weights=w)),
            ece=sum(b['weight']*abs(b['mean']-b['win_rate']) for b in buckets)/sum(w),bins=buckets)
    return out


def replay(rows,threshold,case,fixed=False,deadline=None):
    cash=100*UNIT;high=100*UNIT;equity=100*UNIT;dd=0
    positions=[]
    attempted=set()
    counts=Counter()
    payouts=[]
    held={}
    daily=defaultdict(float)
    def release(now):
        nonlocal cash,equity,high,dd
        while payouts and payouts[0][0]<=now:
            when,slug,payout=heapq.heappop(payouts)
            row=held.pop(slug)
            cash+=payout
            pnl=payout-row['gross']-row['fees']
            equity+=pnl;high=max(high,equity);dd=max(dd,high-equity)
            row['pnl']=pnl/UNIT
            daily[row['day']]+=pnl/UNIT
    for r in sorted(rows,key=lambda z:z['at']):
        release(r['at'])
        if r['slug'] in attempted:continue
        L=r['limit'];unit_allin=L+r['rate']*L*(1-L);p=r['p']
        edge=p-unit_allin
        if edge<threshold:continue
        # Quarter-Kelly budget at the fee-inclusive worst-case limit.
        f=max(0.,(p-unit_allin)/(1-unit_allin))
        budget=min(10.,cash/UNIT,.25*(cash/UNIT)*f)
        q=min_qty(r) if fixed else math.floor(budget/unit_allin*100)/100
        if q+1e-8<min_qty(r):
            counts['below_venue_minimum']+=1;continue
        worst=cost(units(L),units(q))+fees(units(q),units(L),r['rate'])
        if worst>min(cash,10*UNIT):
            counts['budget_reject']+=1;continue
        if not sweep(r['initial'],q,L,r['rate']):
            counts['signal_depth_reject']+=1;continue
        attempted.add(r['slug'])
        fill=order_fill(r,q,case)
        if not fill:counts['arrival_fok_reject']+=1;continue
        gross,fee,levels=fill
        assert gross+fee<=worst+10*len(levels) and gross+fee<=cash and gross+fee<=10*UNIT
        cash-=gross+fee
        row=dict(slug=r['slug'],day=r['day'],at=r['at'],arrival=r['arrivals'][case]['receipt'],qty=q,
                 gross=gross,fees=fee,limit=L,levels=levels,p=p,mid=r['mid'],left=r['left'],pnl=None)
        positions.append(row);held[r['slug']]=row
        if r['winner'] and r['settled']:
            heapq.heappush(payouts,(r['settled'],r['slug'],units(q) if r['winner']=='yes' else 0))
    release(float('inf') if deadline is None else deadline-1)
    bounds=[cash/UNIT-100,cash/UNIT-100+sum(z['qty'] for z in held.values())]
    return dict(intents=len(attempted),fills=len(positions),settled=len(positions)-len(held),cash=round(cash/UNIT,6),
                official_net=round(equity/UNIT-100,6),terminal_net_bounds=[round(n,6) for n in bounds],
                open_cost=sum(z['gross']+z['fees'] for z in held.values())/UNIT,
                fees=sum(r['fees'] for r in positions)/UNIT,max_drawdown=dd/UNIT,skips=dict(counts),
                days={d:round(v,6) for d,v in sorted(daily.items())}),positions


def hash_code():
    return hashlib.sha256(b''.join(f.read_bytes() for f in
        (Path(__file__),Path(records.__file__),HERE/'protocol.md'))).hexdigest()


def save(name,value):
    (HERE/name).write_text(json.dumps(value,indent=2,sort_keys=True)+'\n')


def stage(which):
    if which=='fit':
        rows=[r for d in TRAIN for r in all_records(d)]
        eligible=qualifying(rows,deadline=day_bounds(VALID[0])*UNIT)
        model=fit(eligible);assign(eligible,model)
        valid=[r for d in VALID for r in all_records(d)];assign(valid,model)
        trials=[]
        for threshold in (.01,.03):
            ac=[replay(valid,threshold,c,deadline=day_bounds(TEST[0])*UNIT)[0] for c in (0,1)]
            n=min(r['fills'] for r in ac);net=min(r['terminal_net_bounds'][0] for r in ac)
            trials.append(dict(threshold=threshold,accounts=ac,sample_count=n,score=net,eligible=n>=10 and net>0))
        chosen=max(trials,key=lambda t:(t['eligible'],t['sample_count']>=10,t['score'] if t['sample_count']>=10 else t['sample_count'],t['score'],-t['threshold']))
        save('frozen.json',dict(model=model,threshold=chosen['threshold'],validation_passed=chosen['eligible'],sha256=hash_code()))
        save('fit.json',dict(train_observed=len(rows),train=metrics(eligible),validation_observed=len(valid),
                             validation=metrics(qualifying(valid,deadline=day_bounds(TEST[0])*UNIT)),thresholds=trials))
        print('fitted',len(eligible),'threshold',chosen['threshold'],'validation score',chosen['score'],flush=True)
        return
    frozen=json.loads((HERE/'frozen.json').read_text())
    assert hash_code()==frozen['sha256']
    for name,days in [('test',TEST),('october',['2026-10-18'])]:
        rows=[r for d in days for r in all_records(d)]
        assign(rows,frozen['model'])
        ac={};trades={}
        for case in (0,1):
            for fixed in (False,True):
                key=('stress' if case else 'base')+('_fixed' if fixed else '_kelly')
                ac[key],trades[key]=replay(rows,frozen['threshold'],case,fixed)
        save(name+'.json',dict(orders=ac,markets_observed=len(set(r['slug'] for r in rows)),observations=len(rows),
                               base_calibration=metrics(qualifying(rows)),stress_calibration=metrics(qualifying(rows,1))))
        save(name+'-trades.json',trades)
        print(name,{k:(a['fills'],a['official_net']) for k,a in ac.items()},flush=True)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('stage',choices=('fit','test'))
    stage(p.parse_args().stage)
