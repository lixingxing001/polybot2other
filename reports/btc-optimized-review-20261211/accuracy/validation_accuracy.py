"""用市场首笔模拟成交检验可在下单前计算的方向准确率条件。"""
import csv
import datetime as dt
import gzip
import json
import math
from collections import defaultdict
from pathlib import Path
from statistics import NormalDist

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
TZ = dt.timezone(dt.timedelta(hours=8))
VAL = dt.datetime(2026, 11, 24, tzinfo=TZ).timestamp()
TEST = dt.datetime(2026, 12, 6, tzinfo=TZ).timestamp()
NAMES = ['ask', 'model', 'log_move', 'age', 'log_sigma']


def load_ledger(ledger, name):
    trades = {t['id']:t for t in ledger['trades']}
    payloads = {p['order_id']:p['payload'] for p in ledger['order_phases']}
    rows = []
    for order in ledger['orders']:
        if not order['trade_id']:
            continue
        t = trades[order['trade_id']]
        if t['status'] != 'SETTLED':
            continue
        p = payloads[order['id']]
        if isinstance(p,str):
            p=json.loads(p)
        s=p['signal']
        at=p['submitted_at']
        age=at-p['market']['started_at']
        left=max(.01,p['market']['ends_at']-at)
        move=abs(s['move_bps'])
        z=NormalDist().inv_cdf(.5+(s['confidence']-.5)/.8)
        # 由压缩后的模型分数反推剩余标准差，再除以剩余时间系数。
        # 提交时刻与现价源时刻最多相差数秒，所以这里只是波动强度近似量。
        variance_time=left-40 if left>=60 else left**3/10800
        sigma=move/(z*math.sqrt(max(variance_time,.01)))
        assert t['side']==s['side'] and ((t['payout']>0)==(s['side']==t['outcome']))
        rows.append(dict(market=t['round_id'],day=dt.datetime.fromtimestamp(at,TZ).date().isoformat(),
            origin=name, at=at, settled=t['settled_at'],side=s['side'],win=t['payout']>0,cost=t['stake'],
            net=t['pnl'],ask=s['entry_price'],model=s['confidence'], move=move, log_move=math.log(move),
            age=age,log_sigma=math.log(max(.01,sigma)),sigma=sigma))
    return sorted(rows,key=lambda r:r['at'])


def first_by_market(rows):
    first={}
    for r in sorted(rows,key=lambda r:r['at']):
        first.setdefault(r['market'],r)
    return list(first.values())


def metrics(rows):
    n=len(rows)
    won=sum(r['win'] for r in rows)
    cost=sum(r['cost'] for r in rows)
    pnl=sum(r['net'] for r in rows)
    return dict(n=n,win=won,loss=n-won,wr=won/n if n else None,net=pnl,
                turnover=cost,roi=pnl/cost if cost else None)


def compare(rows,rule):
    keep=[r for r in rows if rule(r)]
    m,b=metrics(keep),metrics(rows)
    by_day=defaultdict(list)
    for r in rows:
        by_day[r['day']].append(r)
    day_counts=[]
    for day,chunk in by_day.items():
        sub=[r for r in chunk if rule(r)]
        day_counts.append([sum(r['win'] for r in sub),len(sub),sum(r['win'] for r in chunk),len(chunk)])
    days=np.array(day_counts)
    generator=np.random.RandomState(20261211)
    # 同一交易日打包重抽，比较留存组与原样本的胜率差。
    boot=np.sum(days[generator.randint(0,len(days),(10000,len(days)))],axis=1)
    good=boot[:,1]>0
    diff=boot[good,0]/boot[good,1]-boot[good,2]/boot[good,3]
    return {**m,'base':b,'kept_frac':m['n']/b['n'],'avoided_misses':b['loss']-m['loss'],
            'discarded_hits':b['win']-m['win'],'actual_days':len(days),
            'delta':m['wr']-b['wr'] if m['n'] else None,
            'paired_day_95':np.quantile(diff,[.025,.975]).tolist() if len(diff) else None}


def fit(train):
    x=np.array([[r[n] for n in NAMES] for r in train])
    y=np.array([r['win'] for r in train],dtype=float)
    mu=x.mean(axis=0); scale=x.std(axis=0); scale[scale<1e-8]=1
    x=np.column_stack([np.ones(len(x)),(x-mu)/scale])
    coeff=np.zeros(x.shape[1]); penalty=np.array([0]+[12]*len(NAMES))
    for _ in range(30):
        pr=1/(1+np.exp(-(x@coeff)))
        hessian=x.T@((pr*(1-pr))[:,None]*x)+np.diag(penalty)
        step=np.linalg.solve(hessian,x.T@(y-pr)-penalty*coeff)
        coeff+=step
        if abs(step).max()<1e-9: break
    def rating(r):
        features=(np.array([r[n] for n in NAMES])-mu)/scale
        return float(coeff[0]+features@coeff[1:])
    return rating,dict(names=NAMES,mean=mu.tolist(),scale=scale.tolist(),coeff=coeff.tolist())


def run():
    legacy=json.load(gzip.open(ROOT/'legacy.json.gz'))
    current=json.load(gzip.open(ROOT/'ledger.json.gz'))
    old=[r for r in load_ledger(legacy['epochs'][-1],'old') if r['at']<legacy['production_epoch_starts_at']]
    cur=load_ledger(current,'current')
    allrows=sorted(old+cur,key=lambda r:r['at'])
    dataset=first_by_market(allrows)
    train=[r for r in dataset if r['at']<VAL and r['settled']<VAL]
    val=[r for r in dataset if VAL<=r['at']<TEST]
    test=[r for r in dataset if r['at']>=TEST]
    predict,params=fit(train)
    # 预置五个单特征/组合对照，以及一个固定正则的五变量模型。候选阈值只看开发段。
    models={'book':lambda r:r['ask'], 'model':lambda r:r['model'],
        'market_model_mean':lambda r:(r['ask']+r['model'])/2,
        'move_time':lambda r:r['move']/math.sqrt(max(1,300-r['age'])),
        'small_disagreement':lambda r:r['ask']-r['model'],'quiet':lambda r:-r['sigma'],
        'ridge5':predict}
    stages={'training':train,'validation':val,'holdout':test,'old':first_by_market(old),
        'current_all':first_by_market(cur),'holdout_all_fills':[r for r in cur if r['at']>=TEST]}
    result={'split':{'val_local':'2026-11-24','test_local':'2026-12-06'},'model':params,'rules':{}}
    for name,fn in models.items():
        cuts=[np.quantile([fn(r) for r in train],q) for q in (.3,.5)]
        for tier,threshold in zip(('70','50'),cuts):
            rule=lambda r:fn(r)>=threshold-1e-10
            result['rules'][f'{name}_{tier}']={'threshold':float(threshold),
                **{k:compare(rs,rule) for k,rs in stages.items()}}
    (HERE/'validation_accuracy.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))
    for k,v in result['rules'].items():
        print(k,'|',*[f"{v[s]['n']}/{v[s]['base']['n']} {v[s]['wr']:.1%} ({v[s]['delta']:+.1%}) pnl={v[s]['net']:.1f} roi={v[s]['roi']:.1%}" for s in ('training','validation','holdout')])
    print('coeff',params)


if __name__=='__main__':
    run()
