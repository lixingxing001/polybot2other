"""Train on one day then score the frozen passive quote rule on four UTC days."""
import argparse
import bisect
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

import polars as pl
from polybot2other.split_candidate import SECOND, SplitQuoteRule, Top, Trade, can_post, fill_quantities, saw_both_buys

HERE = Path(__file__).parent
TRAIN = '2026-08-14'
HELD = [f'2026-08-{i}' for i in (15, 16, 17, 18)]
CONTRACTS, CAP, CAPITAL = 9.99, 10.0, 100.0


@dataclass
class Market:
    slug: str
    start: int
    settled: int | None
    winner: str | None
    minimum: float
    maker_fee_zero: bool
    tape: list
    tops: list
    top_receipts: list

    def top_at(self, now):
        i=bisect.bisect_right(self.top_receipts,now)-1
        return self.tops[i] if i>=0 else None


def daily_data(root,day):
    print('Loading',day,flush=True)
    settings=json.loads((root/f'gamma-settings-{day}.json').read_text())
    meta=(pl.read_parquet(root/'markets.parquet').filter(pl.col('start_time').dt.strftime('%Y-%m-%d')==day)
          .select('market_slug',pl.col('start_time').dt.epoch('us'),pl.col('resolved_received_at').dt.epoch('us'),'winning_outcome')
          .sort('start_time'))
    tape=(pl.scan_parquet(root/'trades'/f'date={day}'/'part-0.parquet')
          .filter((pl.col('side')=='BUY') & pl.col('outcome').is_in(['yes','no']) & (pl.col('size')>0))
          .select('market_slug',pl.col('timestamp').dt.epoch('us').alias('source'),
                  pl.col('local_timestamp').dt.epoch('us').alias('receipt'),'outcome',
                  (pl.col('price')*1000).round().cast(pl.Int64).alias('price'),'size')
          .collect().sort('receipt')
          .unique(subset=['market_slug','source','outcome','price','size'],keep='first',maintain_order=True)
          .partition_by('market_slug',as_dict=True))
    # Published best bid/ask on each native price change; do not invent missing
    # top levels. Sample only completed one-second receipt windows at decisions.
    path=root/'l2'/f'date={day}'/'part-0.parquet'
    top=(pl.scan_parquet(path).filter(pl.col('event_type')=='price_change')
         .select('market_slug',pl.col('timestamp').dt.epoch('us').alias('source'),
                 pl.col('local_timestamp').dt.epoch('us').alias('receipt'),
                 (pl.col('best_bid')*1000).round().cast(pl.Int32).fill_null(0).alias('bid'),
                 (pl.col('best_ask')*1000).round().cast(pl.Int32).fill_null(0).alias('ask'))
         .with_columns(pl.col('market_slug').str.split('-').list.last().cast(pl.Int64).alias('start'))
         .filter(pl.col('receipt').is_between((pl.col('start')-303)*SECOND,(pl.col('start')+20)*SECOND))
         .with_columns(((pl.col('receipt')+SECOND-1)//SECOND).alias('bucket'))
         .group_by('market_slug','bucket').agg(pl.struct('receipt','source','bid','ask').sort_by('receipt').last().alias('top'))
         .unnest('top').sort('receipt').collect(engine='streaming').partition_by('market_slug',as_dict=True))
    markets=[]
    for slug,start,settled,winner in meta.iter_rows():
        t=tape.get((slug,))
        tape_rows=[] if t is None else [Trade(*r) for r in t.select('source','receipt','outcome','price','size').iter_rows()]
        q=top.get((slug,))
        tops=[] if q is None else [Top(*r) for r in q.select('source','receipt','bid','ask').iter_rows()]
        setting=settings.get(slug,{})
        markets.append(Market(slug,start,settled,winner,float(setting.get('minimum',1e9)),
                              setting.get('fee_schedule',{}).get('takerOnly') is True,
                              tape_rows,tops,[row.receipt for row in tops]))
    return markets


def ticket(m,rule,stress):
    if not m.maker_fee_zero or m.minimum>CONTRACTS:
        return None,'settings'
    # Act on a receipt-time grid; the unconditional control uses the identical
    # entry deadline and post-only rejection model.
    for now in range(m.start-300*SECOND,m.start-10*SECOND,3*SECOND):
        if not can_post(m.top_at(now),now,rule.limit):
            continue
        if rule.require_both_buys and not saw_both_buys(m.tape,now,rule.limit):
            continue
        active=now+(3 if stress else 1)*SECOND
        canceled=m.start+(rule.cancel_offset+(2 if stress else 0))*SECOND
        if not can_post(m.top_at(active),active,rule.limit):
            # The mint was sent before the rejection; both residual legs remain.
            return (now,0,0),'post_rejected'
        up,down=fill_quantities(m.tape,active,canceled,rule.limit,CONTRACTS)
        return (now,up,down),'posted'
    return None,'no_entry'


def portfolio(markets,rule,stress,keep=False):
    events=[]
    reasons=Counter()
    for m in markets:
        value,reason=ticket(m,rule,stress)
        if value is None:
            reasons[reason]+=1
            continue
        now,up,down=value
        events.append((now,1,m.slug,m,up,down,reason))
        if m.settled is not None and m.winner in ('yes','no') and m.settled>now:
            events.append((m.settled,0,m.slug,m,up,down,'settlement'))
    cash=high=capital_realized=CAPITAL
    drawdown=0
    open_rows={}
    entered=[]
    pnl_by_day=defaultdict(float)
    for ts,kind,slug,m,up,down,reason in sorted(events):
        day=slug_day(m.start)
        if kind==1:
            if cash+1e-8<CAP:
                reasons['cash']+=1
                continue
            cash-=CAP
            reasons[reason]+=1
            proceeds=(up+down)*(rule.limit/1000-(.01 if stress else 0))
            row={'slug':slug,'day_utc':day,'opened_us':ts,'sold_up':up,'sold_down':down,
                 'sale_revenue':round(proceeds,6),'official_pnl':None}
            open_rows[slug]=row
            entered.append(row)
        elif slug in open_rows:
            row=open_rows.pop(slug)
            credit=row['sale_revenue']+CONTRACTS-(up if m.winner=='yes' else down)
            pnl=credit-CAP
            cash+=credit
            pnl_by_day[day]+=pnl
            capital_realized+=pnl
            high=max(high,capital_realized)
            drawdown=max(drawdown,high-capital_realized)
            row.update(official_pnl=round(pnl,6),settled_us=ts,winner=m.winner)
    min_equity=max_equity=cash
    for row in open_rows.values():
        up,down=row['sold_up'],row['sold_down']
        min_equity+=row['sale_revenue']+CONTRACTS-max(up,down)
        max_equity+=row['sale_revenue']+CONTRACTS-min(up,down)
    output=dict(rule=asdict(rule),stress=stress,markets=len(markets),entered=len(entered),
                active_markets=sum(r['sold_up']+r['sold_down']>0 for r in entered),
                both_legs=sum(r['sold_up']>0 and r['sold_down']>0 for r in entered),
                one_leg=sum((r['sold_up']>0)!=(r['sold_down']>0) for r in entered),
                official_settled=len(entered)-len(open_rows),pending=len(open_rows),
                official_pnl=round(capital_realized-CAPITAL,6),terminal_pnl_bounds=[round(min_equity-CAPITAL,6),round(max_equity-CAPITAL,6)],
                realized_max_drawdown=round(drawdown,6),by_entry_day_official_pnl={d:round(n,6) for d,n in sorted(pnl_by_day.items())},
                cash=round(cash,6),reasons=dict(reasons))
    if keep:output['rows']=entered
    return output


def slug_day(us):
    from datetime import datetime,timezone
    return datetime.fromtimestamp(us/SECOND,timezone.utc).date().isoformat()


def write(name,data):
    (HERE/name).write_text(json.dumps(data,indent=2,sort_keys=True)+'\n')


def model_hash():
    import polybot2other.split_candidate as model
    return hashlib.sha256(Path(__file__).read_bytes()+Path(model.__file__).read_bytes()+(HERE/'protocol.md').read_bytes()).hexdigest()


def run(root,stage):
    if stage=='train':
        markets=daily_data(root,TRAIN)
        trials=[]
        for require in (False,True):
            for limit in (510,520,550):
                for offset in (-5,15):
                    rule=SplitQuoteRule(limit,offset,require)
                    a,b=(portfolio(markets,rule,s) for s in (False,True))
                    eligible=min(a['active_markets'],b['active_markets'])>=10
                    metric=min(a['terminal_pnl_bounds'][0],b['terminal_pnl_bounds'][0])
                    trials.append({'rule':asdict(rule),'base':a,'stress':b,'score':metric,'sample_eligible':eligible})
        best=max(trials,key=lambda t:(t['sample_eligible'],t['score'] if t['sample_eligible'] else min(t['base']['active_markets'],t['stress']['active_markets']),
                                       t['score'],-t['rule']['limit'],-t['rule']['cancel_offset']))
        write('train.json',trials)
        write('frozen.json',{'train':TRAIN,'holdout':HELD,'rule':best['rule'],'training_score':best['score'],
                             'training_eligible':best['sample_eligible'] and best['score']>0,'sha256':model_hash()})
        print('Freeze',best['rule'],best['score'],flush=True)
    else:
        frozen=json.loads((HERE/'frozen.json').read_text())
        if model_hash()!=frozen['sha256']:
            raise ValueError('Model changed after freeze')
        out=SplitQuoteRule(**frozen['rule'])
        markets=[m for d in HELD for m in daily_data(root,d)]
        write('heldout.json',{'selected':[portfolio(markets,out,s,True) for s in (False,True)],
                               'reference_80c':[portfolio(markets,SplitQuoteRule(800,300,False),s) for s in (False,True)]})


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('root',type=Path)
    p.add_argument('stage',choices=('train','holdout'))
    args=p.parse_args()
    run(args.root,args.stage)
