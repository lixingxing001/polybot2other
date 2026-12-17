"""逐场复核首笔命中、两方向合并净盈亏及下单前的方向与幅度。"""
from collections import Counter, defaultdict
import csv
import datetime as dt
import gzip
import json
from pathlib import Path
import random
import statistics


HERE = Path(__file__).resolve().parent
BJ = dt.timezone(dt.timedelta(hours=8))


def read_gz(stem):
    with gzip.open(HERE.parent / stem, 'rt') as f:
        return json.load(f)


def round_rows(ledger, epoch):
    markets = defaultdict(list)
    for order in ledger['orders']:
        markets[order['round_id']].append(order)
    settled = {t['id']: t for t in ledger['trades'] if t['status']=='SETTLED'}
    evidence = {p['order_id']: json.loads(p['payload']) if isinstance(p['payload'],str) else p['payload']
                for p in ledger['order_phases']}
    rows = []
    for slug, orders in markets.items():
        orders.sort(key=lambda o:(o['created_at'],o['id']))
        fills = [o for o in orders if o['trade_id'] in settled]
        if not fills:
            continue
        first = fills[0]
        trades = [settled[o['trade_id']] for o in fills]
        trade = trades[0]
        decision = evidence.get(first['id'], {}).get('signal', {})
        asks = decision.get('entry_price')
        wrong = trade['side'] != trade['outcome']
        assert all(t['outcome']==trade['outcome'] for t in trades)
        assert abs(sum(t['payout']-t['stake']-t['pnl'] for t in trades))<.00001
        assert all((t['payout']>0)==(t['side']==t['outcome']) for t in trades)
        age = first['created_at']-first['started_at']
        prev = orders[:orders.index(first)]
        assert all(o['trade_id'] is None and o['updated_at']<=first['created_at'] for o in prev)
        bp = abs(decision.get('move_bps', first['move_bps']))
        pnl = sum(t['pnl'] for t in trades)
        outlay = sum(t['stake'] for t in trades)
        shares = {side:sum(t['shares'] for t in trades if t['side']==side) for side in ('Up','Down')}
        timestamp=dt.datetime.fromtimestamp(first['created_at'], BJ)
        final = trade.get('final_price')
        target = trade.get('target_price')
        rows.append(dict(epoch=epoch,market=slug,entry_time=timestamp.isoformat(),day=timestamp.date().isoformat(),
                         first_side=first['side'], outcome=trade['outcome'], first_correct=not wrong,
                         age=age, predicted_distance_abs_bps=bp, decision_ask=asks,score=first['confidence'],
                         prior_unfilled=len(prev), prior_opposite=any(o['side']!=first['side'] for o in prev),
                         early_weak=age<60 and bp<5, legs=len(trades), mixed=min(shares.values())>0,
                         cost=outlay, pnl=pnl, net_positive=pnl>0, first_pnl=trade['pnl'],
                         later_pnl=pnl-trade['pnl'], best_outcome_pnl=max(shares.values())-outlay,
                         actual_final_distance_abs_bps=abs(final-target)/target*10000 if final and target else None))
    return sorted(rows, key=lambda r:r['market'])


def stats(rows):
    if not rows: return {'n':0}
    labels=[r for r in rows if r['actual_final_distance_abs_bps'] is not None]
    return {'n':len(rows), 'first_correct':sum(r['first_correct'] for r in rows),
            'net_positive':sum(r['net_positive'] for r in rows), 'pnl':sum(r['pnl'] for r in rows),
            'cost':sum(r['cost'] for r in rows), 'first_pnl':sum(r['first_pnl'] for r in rows),
            'later_pnl':sum(r['later_pnl'] for r in rows), 'locked_loss':sum(r['best_outcome_pnl']<0 for r in rows),
            'final_prices':len(labels), 'final_within_5bp':sum(r['actual_final_distance_abs_bps']<5 for r in labels),
            'median_dist_at_decision':statistics.median(r['predicted_distance_abs_bps'] for r in rows),
            'median_time':statistics.median(r['age'] for r in rows), 'mean_score':statistics.mean(r['score'] for r in rows)}


RULES = {'all':lambda r:True, 'first_failed':lambda r:not r['first_correct'], 'first_correct':lambda r:r['first_correct'],
         'lost_market':lambda r:r['pnl']<0, 'won_market':lambda r:r['pnl']>0,'mixed':lambda r:r['mixed'],
         'single':lambda r:not r['mixed'], 'early_weak':lambda r:r['early_weak'], 'not_early_weak':lambda r:not r['early_weak'],
         'early_stronger':lambda r:r['age']<60 and r['predicted_distance_abs_bps']>=5,
         'later_weak':lambda r:r['age']>=60 and r['predicted_distance_abs_bps']<5,
         'later_stronger':lambda r:r['age']>=60 and r['predicted_distance_abs_bps']>=5,
         'weak':lambda r:r['predicted_distance_abs_bps']<5, 'stronger':lambda r:r['predicted_distance_abs_bps']>=5,
         'resent':lambda r:r['prior_unfilled']>0,'first_submission':lambda r:r['prior_unfilled']==0,
         'prior_opposite':lambda r:r['prior_opposite'], 'up':lambda r:r['first_side']=='Up','down':lambda r:r['first_side']=='Down'}


def summarize(rows):
    return {k:stats(list(filter(f,rows))) for k,f in RULES.items()}


def lift_by_day(rows, key):
    grouped=defaultdict(list)
    for r in rows:
        grouped[r['day']].append(r)
    daily = []
    for group in grouped.values():
        keep=[r for r in group if not r[key]]
        daily.append([len(group),sum(r['first_correct'] for r in group),len(keep),sum(r['first_correct'] for r in keep)])
    rng=random.Random(20261211)
    lifts=[]
    for _ in range(10000):
        sampled=rng.choices(daily,k=len(daily))
        total,correct,n,w=map(sum,zip(*sampled))
        if n:
            lifts.append(100*(w/n-correct/total))
    lifts.sort()
    return {'n_active_days':len(daily),'percentile_2_5':lifts[int(.025*len(lifts))],
            'percentile_97_5':lifts[int(.975*len(lifts))]}


def main():
    current = round_rows(read_gz('ledger.json.gz'),'current')
    old = read_gz('legacy.json.gz')
    archives={e['epoch']:round_rows(e,e['epoch']) for e in old['epochs']}
    assert len(current)==1022
    flat=[r for rows in [*archives.values(), current] for r in rows]
    with (HERE/'market-by-round.csv').open('w', newline='',encoding='utf-8-sig') as f:
        w=csv.DictWriter(f,fieldnames=list(flat[0]))
        w.writeheader()
        w.writerows(flat)
    periods={'all':current, 'to_nov30':[r for r in current if r['day']<'2026-12-01'],
             'dec1_to_dec5':[r for r in current if '2026-12-01'<=r['day']<'2026-12-06'],
             'dec6_to_end':[r for r in current if r['day']>='2026-12-06']}
    result={'current':{k:summarize(v) for k,v in periods.items()},
            'current_by_day':{date:summarize([r for r in current if r['day']==date])
                              for date in sorted({r['day'] for r in current})},
            'archives':{k:summarize(v) for k,v in archives.items()},
            'lift_excluding_early_weak_daybootstrap':{k:lift_by_day(v,'early_weak') for k,v in periods.items()}}
    (HERE/'market-attribution.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))
    print('已结算市场账本行',len(flat))
    for period,stats_by_label in result['current'].items():
        print(period,[(k,stats_by_label[k]['n'],stats_by_label[k].get('first_correct',0),round(stats_by_label[k].get('pnl',0),2))
                      for k in ('all','early_weak','early_stronger','later_weak','later_stronger','mixed','lost_market')])
    print('day-bootstrap',result['lift_excluding_early_weak_daybootstrap'])


if __name__=='__main__':
    main()
