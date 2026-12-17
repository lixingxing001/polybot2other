"""复算当前优化版的实际成交，所有候选过滤仅使用提交时已知字段。"""
import collections, datetime as dt, gzip, json, math, random, statistics
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TZ = dt.timezone(dt.timedelta(hours=8))
def local(t):
    return dt.datetime.fromtimestamp(t,TZ)
def load_data():
    ds=json.loads(gzip.decompress((ROOT/'ledger.json.gz').read_bytes()))
    trades={r['id']:r for r in ds['trades']}
    payloads={r['order_id']:json.loads(r['payload']) for r in ds['order_phases']}
    rows=[]
    for o in ds['orders']:
        p=payloads[o['id']]
        sig=p['signal']
        row=dict(o)
        row.update(ask=sig['entry_price'],model=sig['confidence'],age=o['created_at']-o['started_at'],
                   when=o['created_at'],day=str(local(o['created_at']).date()),out=o['outcome'],
                   edge=float(sig['reason'].split('优势 ')[-1]),v=p['info'].get('paper_protocol','legacy'),
                   delay=p['arrival_delay'])
        if o['trade_id']:
            t=trades[o['trade_id']]
            row.update(pnl=t['pnl'],basis=t['stake'],closed=t['settled_at'],win=t['pnl']>0,qty=t['shares'])
        rows.append(row)
    assert len(set(o['trade_id'] for o in rows if o['trade_id']))==len(trades)==ds['table_count']
    return ds,rows
def cut(o):
    return '开发' if o['day']<'2026-12-01' else '验证' if o['day']<'2026-12-06' else '留出'
def filled(rows):return [r for r in rows if r['trade_id']]
def calc(rows):
    t=filled(rows)
    if not t:return dict(orders=len(rows),n=0)
    units=sum(r['qty'] for r in t); stake=sum(r['basis'] for r in t)
    pnl=sum(r['pnl'] for r in t); wins=sum(r['win'] for r in t)
    eq=peak=dd=0.; start=trough=None; peak_at=None
    for r in sorted(t,key=lambda r:(r['closed'],r['trade_id'])):
        eq+=r['pnl']
        if eq>peak: peak=eq;peak_at=r['closed']
        if peak-eq>dd: dd=peak-eq;start=peak_at;trough=r['closed']
    dates=collections.defaultdict(float)
    for r in t: dates[r['day']]+=r['pnl']
    return dict(orders=len(rows),n=len(t),days=len(dates),wins=wins,win=wins/len(t),net=pnl,dd=dd,
        dd_range=[str(local(v)) if v else None for v in (start,trough)],cost=stake,roi=pnl/stake,fee=sum(r['fee'] for r in t),
        per_trade=pnl/len(t),score=statistics.mean(r['model'] for r in t),avg_ask=statistics.mean(r['ask'] for r in t),
        break_even=stake/units,daily_pos=sum(v>0 for v in dates.values()),wort=min(dates.values()),best=max(dates.values()),
        share_roi_norm=statistics.mean(r['pnl']/r['basis'] for r in t),shock=pnl-.01*units)
def period_stats(rows):return {s:calc([r for r in rows if cut(r)==s]) for s in ('开发','验证','留出')}
RULES={'现规则':lambda r:True,'开局满60秒':lambda r:r['age']>=60,
       '仅开局首60秒':lambda r:r['age']<60,'卖一不超过0.60':lambda r:r['ask']<=.6,
       '卖一不超过0.65':lambda r:r['ask']<=.65,'含费优势至少5%':lambda r:r['edge']>=.05}
def make_report():
    ds,rows=load_data()
    output=dict(cutoff=ds['cutoff'],actual=calc(rows),tests={},groups={})
    for k,f in RULES.items():
        subset=[r for r in rows if f(r)]
        output['tests'][k]={**period_stats(subset),'全期':calc(subset)}
    groups={'方向':lambda r:r['side'],'单笔预算':lambda r:r['requested_cash'],'成交日':lambda r:r['day'],'协议':lambda r:r['v'],
        '入场阶段':lambda r:'0~60s' if r['age']<60 else '60~120s' if r['age']<120 else '120~180s' if r['age']<180 else '180s以上',
        '信号卖一':lambda r:'<0.50' if r['ask']<.50 else '0.50~0.60' if r['ask']<.60 else '0.60~0.65' if r['ask']<.65 else '0.65~0.70' if r['ask']<.70 else '>=0.70',
        '信号方向幅度bps':lambda r:'<5' if abs(r['move_bps'])<5 else '5~10' if abs(r['move_bps'])<10 else '>=10',
        '模型分数':lambda r:'<0.65' if r['model']<.65 else '0.65~0.75' if r['model']<.75 else '>=0.75',
        '含费优势':lambda r:'<0.05' if r['edge']<.05 else '0.05~0.10' if r['edge']<.10 else '>=0.10'}
    for k,func in groups.items():
        buckets=collections.defaultdict(list)
        for r in rows:buckets[str(func(r))].append(r)
        output['groups'][k]={a:calc(sub) for a,sub in buckets.items()}
    (ROOT/'review.json').write_text(json.dumps(output,ensure_ascii=False,indent=2))
    return output
if __name__=='__main__':
    out=make_report()
    for label,stats in out['tests'].items():print(label,[(k,s['n'],round(s['net'],2),round(s['dd'],2),round(100*s['roi'],2)) for k,s in stats.items()])
    for label,stats in out['groups'].items():print(label,[(k,s['n'], round(s.get('net',0),2), round(100*s.get('win',0),1)) for k,s in sorted(stats.items())])
