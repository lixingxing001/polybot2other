"""提交时的可用参考价与事后路径分开提取，终局标签只用于训练和复核。"""
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime,timezone
import gzip,json
from pathlib import Path
import numpy as np
from sklearn.linear_model import LogisticRegression
from signal_features import values,predict,NAMES

D=Path(__file__).resolve().parent
raw=json.load(gzip.open(D.parent/'ledger.json.gz','rt'))
ticks=json.load(gzip.open(D/'ticks.json.gz','rt'))
orders={o['trade_id']:o for o in raw['orders'] if o['trade_id']}
ph={a['order_id']:json.loads(a['payload']) for a in raw['order_phases']}
def read_at(seq,at):
    for s,rec,p,snapshot in reversed(seq):
        if s<=at and rec<=at:
            return (s,rec,p) if at-s<=4000 and at-rec<=2500 and not snapshot else None
    return None

def classify_drift(direction,price,target):
    return (price-target)*(1 if direction=='Up' else -1)

rows=[]
for t in raw['trades']:
    o=orders[t['id']]
    payload=ph[o['id']]
    now=payload['submitted_at'];frame=ticks[str(t['id'])]
    target=payload['market']['target_price'];side=t['side']
    s=read_at(frame['spot'],now*1000)
    tw=read_at(frame['twap'],now*1000)
    sig=payload['signal'];spot=[]
    if s:
        spot=[(stamp,price) for stamp,received,price,snapshot in frame['spot'] if received<=now*1000 and s[0]-120000<=stamp<=s[0]]
    x=values(spot,tw[2] if tw else None,target,side,sig['entry_price'],sig['confidence'],sig['move_bps'],now-t['started_at'])
    # 后续路径仅用于归因，同一公式分别读取时点上已到达的价格。
    after={}
    for sec in (0,30,60):
        ts=now+sec
        a=read_at(frame['twap'],ts*1000) if ts<t['ends_at'] else None
        v=None if not a else classify_drift(side,a[2],target)
        after[str(sec)]='missing' if v is None else 'aligned' if v>0 else 'tied' if v==0 else 'opposite'
    rows.append(dict(trade=t['id'],market=t['round_id'],side=side,when=now,settled=t['settled_at'],win=t['outcome']==side,
              x=x,ask=sig['entry_price'],confidence=sig['confidence'],cost=t['stake'],pnl=t['pnl'],twap_path=after))
first={}
for r in sorted(rows,key=lambda z:z['when']):
    first.setdefault(r['market'],r)
rows=list(first.values())
cut=datetime(2026,11,25,tzinfo=timezone.utc).timestamp()
dec=datetime(2026,12,6,tzinfo=timezone.utc).timestamp()
usable=[r for r in rows if r['x'] is not None]
train=[r for r in usable if r['when']<cut and r['settled']<cut]
X=np.array([r['x'] for r in train]);y=np.array([r['win'] for r in train])
mu=X.mean(axis=0);std=np.maximum(X.std(axis=0),1e-6)
# 八个预定义解释变量，正则强度固定；保留约60%的训练机会作准确率与覆盖率折中。
model=LogisticRegression(C=.25,solver='lbfgs',max_iter=500).fit(np.clip((X-mu)/std,-4,4),y)
param=dict(mean=mu.tolist(),std=std.tolist(),weight=model.coef_[0].tolist(),intercept=model.intercept_[0],features=NAMES)
param['threshold']=float(np.quantile([predict(r['x'],param) for r in train],.40))
param['price_threshold']=float(np.quantile([r['ask'] for r in train],.40))
(D/'classifier.json').write_text(json.dumps(param,indent=2))
def summarize(records):
    return dict(n=len(records),correct=sum(r['win'] for r in records),net=round(sum(r['pnl'] for r in records),6),cost=round(sum(r['cost'] for r in records),6))
out={}
for label,group in [('开发',train),('十一月末至十二月初',[r for r in rows if cut<=r['when']<dec]),('十二月后段',[r for r in rows if r['when']>=dec]),('全期',rows)]:
    good=[r for r in group if r['x'] is not None]
    out[label]=dict(all=summarize(group),data=summarize(good),admitted=summarize([r for r in good if predict(r['x'],param)>=param['threshold']]),
        price_only=summarize([r for r in good if r['ask']>=param['price_threshold']]))
for label,key in [('入场','0'),('入场后30秒','30'),('入场后60秒','60')]:
    out[label]={k:summarize([r for r in rows if r['twap_path'][key]==k]) for k in ('aligned','opposite','tied','missing')}
out['轨迹']={}
for a in ('aligned','opposite','tied','missing'):
    for b in ('aligned','opposite','tied','missing'):
        rs=[r for r in rows if r['twap_path']['0']==a and r['twap_path']['60']==b]
        out['轨迹'][f'{a}/{b}']=summarize(rs)
(D/'reference_features.json').write_text(json.dumps(rows,ensure_ascii=False,separators=(',',':')))
(D/'reference_summary.json').write_text(json.dumps(out,ensure_ascii=False,indent=2))
for k,v in out.items():print(k,v)
