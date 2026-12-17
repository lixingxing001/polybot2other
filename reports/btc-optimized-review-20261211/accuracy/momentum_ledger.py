"""按原已成交订单的决策前可知行情，检验短期方向是否能筛出错单。"""
import gzip
import json
from collections import defaultdict
from pathlib import Path
import sys
from datetime import datetime, timezone, timedelta

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parents[2]/'src'))
from polybot2other.optimized_plus import momentum30_context

def fresh(records,clock):
    eligible=[r for r in records if not r[3] and 0<=clock-r[0]<=4000 and 0<=clock-r[1]<=2500]
    return max(eligible,key=lambda r:r[0],default=None)

def run():
    tz=timezone(timedelta(hours=8))
    ds=json.load(gzip.open(HERE.parent/'ledger.json.gz','rt'))
    ticks=json.load(gzip.open(HERE/'ticks.json.gz','rt'))
    orders={o['trade_id']:o for o in ds['orders'] if o['trade_id']}
    signals={p['order_id']:json.loads(p['payload']) for p in ds['order_phases']}
    all_stats={}
    # 主分析和提前一秒的敏感性分析均只有当时已接收的信息。
    for lag in (0,1):
        groups=defaultdict(list)
        examples=[]
        audit=[]
        for t in sorted(ds['trades'],key=lambda tr: (tr['opened_at'],tr['id'])):
            order=orders[t['id']]
            p=signals[order['id']]
            at=p['submitted_at']-lag
            target=p['market']['target_price']
            side=p['signal']['side']
            assert side==t['side'] and 0<target
            f=ticks[str(t['id'])]
            spot=fresh(f['spot'],at*1000)
            twap=fresh(f['twap'],at*1000)
            m=None
            if spot:
                rows=((s,px,rc) for s,rc,px,_ in f['spot'] if s<=spot[0] and rc<=at*1000)
                m=momentum30_context(rows,decision_at=at,forecast_source_ms=spot[0])['momentum_30_bps']
            sign=1 if side=='Up' else -1
            if m is None or twap is None:
                label='missing'
            elif twap[2]==target:
                label='twap_equal_target'
            else:
                label=f"motion={int(sign*m>0)}/twap={int(sign*(twap[2]-target)>0)}"
            day=datetime.fromtimestamp(at,tz).date().isoformat()
            groups['全期',label].append(t)
            groups['12月' if day>='2026-12-01' else '11月',label].append(t)
            if lag==0:
                audit.append(dict(market=t['round_id'],id=t['id'],side=t['side'],day=day,
                    at=at,known_group=label,target=target,momentum_bps=m,
                    twap=twap[2] if twap else None,ask=p['signal']['entry_price'],
                    correct=t['side']==t['outcome'],net=t['pnl']))
            if label!='missing' and t['pnl']<0 and len(examples)<10:
                examples.append(dict(round_id=t['round_id'],trade_id=t['id'],day=day,side=side,
                    ask=p['signal']['entry_price'],target=target,twap=twap[2],momentum_bps=m,group=label))
        out={}
        for (period,label), selected in sorted(groups.items()):
            out.setdefault(period,{})[label]=dict(n=len(selected),wins=sum(t['pnl']>0 for t in selected),
                net=round(sum(t['pnl'] for t in selected),6),unique_markets=len(set(t['round_id'] for t in selected)))
        all_stats[str(lag)]={'groups':out,'examples':examples}
        print(lag,out)
        if lag==0:
            with gzip.open(HERE/'momentum-ledger-audit.json.gz','wt') as f:
                json.dump(audit,f)
    (HERE/'momentum_ledger.json').write_text(json.dumps(all_stats,indent=2,ensure_ascii=False)+'\n')

if __name__=='__main__':
    run()
