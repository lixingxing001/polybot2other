"""Reconstruct a still-forming opening TWAP, then cross confirmed displayed Up quotes."""
import argparse
from bisect import bisect_right, bisect_left
from collections import defaultdict
from datetime import datetime, timezone
import gzip
import heapq
import json
import math
from pathlib import Path
from statistics import stdev
import sys

import polars as pl

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'passive'))
from replay import META, RAW, oracle

CACHE = RAW.parents[1] / 'twap-r2' / 'preopen-v1'
MAX_AGE = 4000


def preopen(stamps, spot, start, now):
    j = bisect_right(stamps, now) - 1
    while j >= 0 and spot[stamps[j]][2] > now:
        j -= 1
    if j < 0 or now-stamps[j] > MAX_AGE:
        return None
    asof = stamps[j]
    d = (start-asof)/60000
    if not 0 < d < 1:
        return None
    def index(t):
        i = bisect_right(stamps, t) - 1
        while i >= 0 and spot[stamps[i]][2] > now:
            i -= 1
        return i if i >= 0 and t-stamps[i] <= MAX_AGE else None
    begin = start-60000
    first = index(begin)
    if first is None:
        return None
    cursor, last_price, last_stamp, integral = begin, spot[stamps[first]][1], stamps[first], 0.
    for i in range(first+1, j+1):
        t = stamps[i]
        if spot[t][2] > now:
            continue
        if t-last_stamp > MAX_AGE:
            return None
        integral += last_price*(t-cursor)/60000
        cursor, last_price, last_stamp = t, spot[t][1], t
    end_minute = asof//60000*60000
    marks = [index(t) for t in range(end_minute-30*60000, end_minute+1, 60000)]
    if None in marks:
        return None
    px = [spot[stamps[i]][1] for i in marks]
    sigma = stdev(b-a for a,b in zip(px,px[1:]))
    if sigma <= 0:
        return None
    displacement = last_price*(1-d)-integral
    deviation = sigma*math.sqrt(5+d-2/3+d**3/3-d**2)
    old = index(asof-15000)
    return .5*math.erfc(-displacement/(deviation*math.sqrt(2))), old is not None and last_price>spot[stamps[old]][1]


def load(day):
    path = CACHE / (day+'.json.gz')
    if path.exists():
        with gzip.open(path,'rt') as f:
            return json.load(f)
    info=json.loads((META/(day+'-contract.json')).read_text())
    markets=pl.read_parquet(RAW/'markets.parquet').select('market_slug','winning_outcome',
                pl.col('resolved_received_at').dt.epoch('ms'))
    # A UTC day partition may contain overlapping rounds; constrain by market start.
    start_day=int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp()*1000)
    next_day=datetime.fromtimestamp((start_day/1000)+86400,timezone.utc).date().isoformat()
    prev_day=datetime.fromtimestamp((start_day/1000)-86400,timezone.utc).date().isoformat()
    files=[RAW/'l2'/f'date={d}'/'part-0.parquet' for d in (prev_day,day,next_day)]
    valid=[str(p) for p in files if p.exists()]
    src=pl.col('timestamp').dt.epoch('us')/1000
    rx=pl.col('local_timestamp').dt.epoch('us')/1000
    market_start=pl.col('market_slug').str.split('-').list.last().cast(pl.Int64)*1000
    books=(pl.scan_parquet(valid).filter((pl.col('event_type')=='book') &
                    market_start.is_between(start_day,start_day+86399999) & (rx-market_start).is_between(-34000,74000))
           .select('market_slug',src.alias('src'),rx.alias('rx'),pl.col('bid_prices').list.max().alias('bid'),
             pl.col('ask_prices').list.min().alias('ask'),
             pl.col('bid_sizes').list.get(pl.col('bid_prices').list.arg_max(),null_on_oob=True).alias('bs'),
             pl.col('ask_sizes').list.get(pl.col('ask_prices').list.arg_min(),null_on_oob=True).alias('az'))
           .sort('rx').collect())
    lookup=defaultdict(list)
    for slug,source,receipt,b,a,bs,az in books.iter_rows():
        lookup[slug].append((receipt,source,b,a,bs,az))
    ticks=oracle(day,'chainlink_streams')
    stamps=sorted(ticks)
    result=[]
    for slug,winner,settled in markets.iter_rows():
        if slug not in info:continue
        start=int(slug.rsplit('-',1)[1])*1000
        spec=info[slug]
        if (not start_day<=start<start_day+86400000 or spec['config'].get('twapLookbackSeconds')!=60
                or spec['source']!='https://data.chain.link/streams/btc-usd-twap-60s-streams'
                or json.loads(spec['sides'])!=['Up','Down'] or not spec['enabled'] or spec['fee']['exponent']!=1):
            continue
        source_rows=lookup[slug]
        times=[b[0] for b in source_rows]
        frames=[]
        for now in range(start-30000,start+71000,1000):
            i=bisect_right(times,now)-1
            if i<0:continue
            rx,source,b,a,bs,az=source_rows[i]
            if (source>rx or rx>now or not 0 <= now-source<=3000 or not a or not b or not 0<b<a<1
                    or bs is None or az is None or min(bs,az)<=0):
                continue
            model=preopen(stamps,ticks,start,now) if now<start else None
            frames.append([now,source,rx,b,a,bs,az,*((model or (None,False)))])
        official={'["1", "0"]':'yes','["0", "1"]':'no'}.get(json.dumps(json.loads(spec['prices'])))
        if winner!=official or settled is None or settled<start+300000:
            winner=settled=None
        result.append(dict(slug=slug,start=start,minimum=spec['min'],rate=spec['fee']['rate'],
                           winner=winner,receipt=settled,frames=frames))
    result.sort(key=lambda r:r['start'])
    CACHE.mkdir(parents=True,exist_ok=True)
    with gzip.open(path,'wt') as f:json.dump(result,f,separators=(',',':'))
    return result


def trade(r,group,stress,cash):
    start=r['start']
    delay=6000 if stress else 1000
    fraction=.25 if stress else 1.
    rate=max(r['rate'],.05) if stress else r['rate']
    def fee(px):return rate*px*(1-px)
    intent=None
    qty=expense=proceeds=sold=0
    attempted=False
    exit_attempts=0
    entry=None
    for now,source,rx,b,a,bs,az,p,trend in r['frames']:
        ok=(p is not None and p-a-fee(a)>=.03 and (group!='C' or (trend and p>=.55)))
        if intent:
            buy,at,limit,desired=intent
            if now-at>10000 or (buy and now>=start):
                intent=None
            elif source>at and rx>=at+delay and now>=at+delay:
                if buy and ok and a<=limit:
                    size=math.floor(min(desired,az*fraction,cash/(a+fee(a)))*100+1e-8)/100
                    if size>=r['minimum'] and size*a>=1:
                        qty=size
                        expense=qty*(a+fee(a))
                        entry=now
                elif not buy and b>=limit:
                    size=math.floor(min(desired,bs*fraction)*100+1e-8)/100
                    if size>=r['minimum']:
                        sold=size
                        proceeds=sold*(b-fee(b))
                intent=None
            continue
        if now<start and not attempted and ok:
            desired=math.floor(min(10,cash)/(a+fee(a))*100)/100
            if min(desired,az*fraction)<r['minimum'] or desired*a<1:continue
            intent=(True,now,a,desired)
            attempted=True
        elif (group!='A' and qty and not sold and start+30000<=now<=start+60000):
            if bs*fraction>=r['minimum']:
                intent=(False,now,b,qty)
                exit_attempts+=1
    return attempted,expense,qty,sold,proceeds,entry


def run(data,group,stress):
    cash=1000.
    payouts=[]
    rows=[]
    signals=0
    for r in data:
        while payouts and payouts[0][0]<=r['start']-30000:
            cash+=heapq.heappop(payouts)[1]
        tried,cost,qty,sold,proceeds,entry=trade(r,group,stress,cash)
        signals+=tried
        if not cost:continue
        cash+=proceeds-cost
        payout=(qty-sold) if r['winner']=='yes' else 0
        if r['receipt'] is not None:heapq.heappush(payouts,(r['receipt'],payout))
        rows.append(dict(slug=r['slug'],at=entry,cost=cost,sold=sold,pnl=proceeds+payout-cost,
                         unresolved=qty>sold and r['winner'] is None))
    cash+=sum(x[1] for x in payouts)
    assert abs(cash-1000-sum(x['pnl'] for x in rows))<1e-5
    daily=defaultdict(float)
    for x in rows:
        daily[datetime.fromtimestamp(x['at']/1000,timezone.utc).date().isoformat()]+=x['pnl']
    return dict(rule=group,stress=stress,markets=len(data),signals=signals,fills=len(rows),sold=sum(x['sold']>0 for x in rows),
                unresolved=sum(x['unresolved'] for x in rows),cash=round(cash,5),net=round(cash-1000,5),
                daily={d:round(p,5) for d,p in daily.items()},fills_detail=rows)


if __name__=='__main__':
    cli=argparse.ArgumentParser()
    cli.add_argument('days',nargs='+')
    cli.add_argument('--groups',nargs='+',default=list('ABC'),choices=list('ABC'))
    cli.add_argument('--output',type=Path,required=True)
    args=cli.parse_args()
    data=[r for d in args.days for r in load(d)]
    data.sort(key=lambda r:r['start'])
    results=[run(data,g,stress) for g in args.groups for stress in (False,True)]
    args.output.write_text(json.dumps(results,separators=(',',':'))+'\n')
    for r in results:print({k:v for k,v in r.items() if k!='fills_detail'})
