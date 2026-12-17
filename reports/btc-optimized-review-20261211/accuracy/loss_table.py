"""将每个净亏市场与首笔方向、提交时证据和结算后的诊断分列，均可追到原市场。"""
import csv,gzip,json
from pathlib import Path
from momentum_ledger import fresh,momentum30_context
D=Path(__file__).resolve().parent
rows=[r for r in csv.DictReader((D/'market-by-round.csv').open(encoding='utf-8-sig')) if r['epoch']=='current']
features={r['market']:r for r in json.loads((D/'reference_features.json').read_text())}
ticks=json.load(gzip.open(D/'ticks.json.gz','rt'))
ds=json.load(gzip.open(D.parent/'ledger.json.gz','rt'))
signals={s['order_id']:json.loads(s['payload']) for s in ds['order_phases']}
orders={o['trade_id']:o for o in ds['orders'] if o['trade_id']}
groups={}
fout=(D/'当前账户亏损市场.csv').open('w',encoding='utf-8-sig',newline='')
w=csv.writer(fout)
w.writerow(['市场','首笔提交时间（北京）','距开局（秒）','首笔方向','官方方向','首笔判对','买入方向数','全场净盈亏（美元）','首笔预测偏离开盘线（绝对基点）','首笔模型分数','首笔卖一','首分钟弱信号','首笔前30秒动量（带正负基点）','首笔时最新60秒均价相对首笔方向','首笔后60秒均价相对首笔方向（事后）','两边结算中较佳的净盈亏（美元）','候选入场条件'])
for r in rows:
    x=features[r['market']];tr=x['trade'];p=signals[orders[tr]['id']]
    at=p['submitted_at']*1000
    stream=ticks[str(tr)];spot=fresh(stream['spot'],at);tw=fresh(stream['twap'],at)
    m=None
    if spot:
        history=((s,px,rec) for s,rec,px,_ in stream['spot'] if s<=spot[0] and rec<=at)
        m=momentum30_context(history,decision_at=at/1000,forecast_source_ms=spot[0])['momentum_30_bps']
    sign=1 if r['first_side']=='Up' else -1
    valid='缺失' if tw is None or m is None else '符合' if sign*m>0 and sign*(tw[2]-p['market']['target_price'])<0 else '不符合'
    stats=groups.setdefault(valid,dict(n=0,w=0,net=0))
    stats['n']+=1;stats['w']+=x['win'];stats['net']+=x['pnl']
    path=x['twap_path']
    meaning={'aligned':'同侧','opposite':'另一侧','tied':'相等','missing':'缺失'}
    if float(r['pnl'])<0:
        w.writerow([r['market'],r['entry_time'],round(float(r['age']),2),r['first_side'],r['outcome'],'是' if x['win'] else '否',
                    '2' if r['mixed']=='True' else '1',r['pnl'],round(float(r['predicted_distance_abs_bps']),3),r['score'],r['decision_ask'],
                    '是' if r['early_weak']=='True' else '否',round(m,3) if m is not None else '',meaning[path['0']],meaning[path['60']],r['best_outcome_pnl'],valid])
fout.close()
assert sum(g['n'] for g in groups.values())==1022 and sum(g['w'] for g in groups.values())==680
assert len(list(csv.reader((D/'当前账户亏损市场.csv').open(encoding='utf-8-sig'))))==349
(D/'first-signal-candidate.json').write_text(json.dumps(groups,ensure_ascii=False,indent=2))
print(groups)
