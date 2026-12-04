"""One outstanding post-only Up quote, matched against recorded same-token aggressors."""
import argparse
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date, timedelta
import gzip
import heapq
import json
import math
from pathlib import Path

import polars as pl

from polybot2other.twap_feed import forecast

ROOT = Path(__file__).resolve().parents[3]
RAW = ROOT / 'data/backtest-cache/pmdata/92fb114'
META = ROOT / 'data/backtest-cache/optimization-20261129/fixing'
HERE = Path(__file__).resolve().parent
STORE = ROOT / 'data/backtest-cache/twap-r2/passive'


def oracle(day, channel):
    dates = [(date.fromisoformat(day) - timedelta(days=1)).isoformat(), day]
    sources = [RAW/channel/f'date={d}/BTCUSD.parquet' for d in dates]
    ticks = {}
    for path in sources:
        if not path.exists() and path == sources[0]:
            continue
        q = pl.scan_parquet(path).select(pl.col('observationsTimestamp').dt.epoch('ms'),
                pl.col('price').cast(pl.Float64)/1e18, pl.col('receiveMicrosecondTimestamp').dt.epoch('us')/1000)
        for stamp, px, receipt in q.collect().iter_rows():
            if stamp not in ticks or receipt < ticks[stamp][2]:
                ticks[stamp] = (stamp,px,receipt)
    return ticks


def records(day):
    dest = STORE/(day+'.json.gz')
    if dest.is_file():
        with gzip.open(dest,'rt') as stream:
            return json.load(stream)
    meta = json.loads((META/(day+'-contract.json')).read_text())
    spot = oracle(day,'chainlink_streams')
    twap = oracle(day,'chainlink_streams_twap60s')
    stamps = sorted(spot)
    prices = [spot[k] for k in stamps]
    bid = pl.col('bid_prices').list.max()
    ask = pl.col('ask_prices').list.min()
    src = pl.col('timestamp').dt.epoch('us')/1000
    rx = pl.col('local_timestamp').dt.epoch('us')/1000
    lf = pl.scan_parquet(RAW/'l2'/f'date={day}/part-0.parquet')
    # Take the most recent observed full snapshot. No normalization of Down liquidity.
    quotes = lf.filter(pl.col('event_type')=='book').select('market_slug',src.alias('source'),rx.alias('rx'),
            bid.alias('bid'),ask.alias('ask')).sort('rx').collect()
    tape = pl.scan_parquet(RAW/'trades'/f'date={day}/part-0.parquet').filter(pl.col('outcome')=='yes').select(
            'market_slug',src.alias('source'),rx.alias('rx'),'price','size','side').sort('rx').collect()
    trade_rows = defaultdict(list)
    seen = set()
    for slug, stamp, received, price, qty, side in tape.iter_rows():
        key = (slug,stamp,price,qty,side)
        if key not in seen and stamp <= received and 0 < price < 1 and qty > 0 and side in ('SELL','BUY'):
            trade_rows[slug].append([received,stamp,price,qty,side])
            seen.add(key)
    by_market = defaultdict(list)
    for slug, source, received, b, a in quotes.iter_rows():
        by_market[slug].append((received,source,b,a))
    markets = pl.read_parquet(RAW/'markets.parquet').select('market_slug','winning_outcome',
            pl.col('resolved_received_at').dt.epoch('ms'))
    retained = []
    for slug,winner,resolved in markets.iter_rows():
        if slug not in meta:
            continue
        rules=meta[slug]
        if (rules['source']!='https://data.chain.link/streams/btc-usd-twap-60s-streams'
                or rules['config']['twapLookbackSeconds']!=60 or not rules['fee']['takerOnly']
                or json.loads(rules['sides'])!=['Up','Down']):
            continue
        start=int(slug.rsplit('-',1)[1])*1000
        end=start+300_000
        ticks=by_market[slug]
        receipts=[x[0] for x in ticks]
        opening=twap.get(start)
        frames=[]
        for now in range(start,end,3000):
            j=bisect_right(receipts,now)-1
            if j<0: continue
            received,source,b,a=ticks[j]
            if (b is None or a is None or not 0<b<a<1 or not 0<=now-source<=3000
                    or not 0<=now-received<=3000):
                continue
            if not opening or opening[2]>now: continue
            low=bisect_left(stamps,now-1868000)
            high=bisect_right(stamps,now)
            model=forecast(opening[1],end//1000,now,prices[low:high])
            if 'p_up' not in model: continue
            old=spot.get(model['as_of_ms']-15000)
            trend=bool(old and old[2]<=now and model['spot']>old[1])
            frames.append([now,source,received,b,a,model['p_up'],trend])
        state=json.loads(rules['prices'])
        official='yes' if state==['1','0'] else 'no' if state==['0','1'] else None
        if winner!=official or resolved is None or resolved<end:
            winner=resolved=None
        retained.append(dict(slug=slug,start=start,winner=winner,receipt=resolved,minimum=rules['min'],
            frames=frames,trades=[r for r in trade_rows[slug] if start<=r[0]<end]))
    retained.sort(key=lambda x:x['start'])
    STORE.mkdir(parents=True,exist_ok=True)
    with gzip.open(dest,'wt') as stream:json.dump(retained,stream,separators=(',',':'))
    return retained


def allow(name, age, bid, ask, p, trend):
    if not 10<=age<=180 or not .10<=bid<=.85: return False
    limit=math.floor((bid-.01)*100+1e-7)/100
    if p-limit<.05: return False
    if name=='Q': return True
    if p<.55 or (bid+ask)/2<.55 or not trend: return False
    return name=='M' or (age<=60 and abs(p-(ask+bid)/2)<=.10)


def execute(round_,rule,slow,cash):
    latency, fraction = (6000,.10) if slow else (1000,.25)
    start=round_['start']
    end=start+300_000
    events = [(f[0],1,f) for f in round_['frames']]
    events.extend((r[0],0,r) for r in round_['trades'])
    events.sort(key=lambda x:(x[0],x[1]))
    shares=expense=proceeds=0.
    attempted=False
    pending=live=None
    for now,kind,row in events:
        if live and now >= live['until']:
            live = None
        if kind==0:
            _,source,px,qty,aggressor=row
            if not live or source<=live['from'] or source>=live['until']:continue
            buy=live['buy']
            through=(aggressor=='SELL' and px<live['px']) if buy else (aggressor=='BUY' and px>live['px'])
            if not through:continue
            fill=min(live['left'],math.floor(qty*fraction*100)/100)
            if fill<=0:continue
            live['left']-=fill
            if buy:
                shares+=fill
                expense+=fill*live['px']
            else:
                shares-=fill
                proceeds+=fill*live['px']
            if live['left']<.009:live=None
            continue
        _,source,rx,bid,ask,p,trend=row
        if live:continue
        if pending:
            if now-pending['time']>12_000:
                pending=None
            elif now-pending['time']>=latency and source>pending['time'] and rx>=pending['time']+latency:
                buy=pending['buy']
                limit=pending['px']
                if (buy and limit<ask) or (not buy and limit>bid):
                    live=dict(buy=buy,px=limit,left=pending['qty'],**{'from':now,'until':min(now+15_000,end)})
                pending=None
            continue
        buy=not attempted
        if buy:
            if not allow(rule,(now-start)/1000,bid,ask,p,trend):continue
            limit=math.floor((bid-.01)*100+1e-7)/100
            qty=math.floor(min(cash,10)/limit*100)/100
            if qty<round_['minimum'] or qty*limit<1:continue
            attempted=True
        else:
            if shares+1e-8<round_['minimum'] or ask-p<.02:continue
            limit=math.ceil(ask*100-1e-7)/100
            if limit>=1:continue
            qty=math.floor(shares*100+1e-7)/100
        pending=dict(px=limit,qty=qty,buy=buy,time=now)
    assert -.00001<=shares and expense<=min(cash,10)+.00001
    return attempted,expense,proceeds,max(0,shares)


def replay(data,rule,slow):
    settlements=[]
    cash=1000.
    fills=[]
    signals=0
    worst=0.
    open_cost=0.
    def collect(before):
        nonlocal cash
        while settlements and settlements[0][0]<=before:
            _,payout=heapq.heappop(settlements)
            cash+=payout
    for row in data:
        collect(row['start'])
        attempted,spent,sold,shares=execute(row,rule,slow,cash)
        signals+=attempted
        if not spent:continue
        cash+=sold-spent
        if shares and row['winner'] is None:
            open_cost+=spent-sold
        payout=shares if row['winner']=='yes' else 0
        if row['receipt'] is not None:heapq.heappush(settlements,(row['receipt'],payout))
        fills.append((row['slug'],sold+payout-spent,spent,sold,shares,row['winner']))
    collect(float('inf'))
    pnl=[r[1] for r in fills]
    return dict(rule=rule,stress=slow,markets=len(data),signals=signals,bought=len(fills),
        sold=sum(r[3]>0 for r in fills),unresolved=sum(r[4]>0 and r[5] is None for r in fills),
        open_net_cash_outlay=round(open_cost,5),ending_cash=round(cash,5),lower_pnl=round(cash-1000,5),
        ex_best=round(sum(pnl)-max(pnl,default=0),5),days={str(day):round(sum(r[1] for r in fills
            if int(r[0].rsplit('-',1)[1])//86400==day),5) for day in sorted({r['start']//86400000 for r in data})},
        fills=fills)


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('dates',nargs='+');p.add_argument('--rules',nargs='+',choices=['Q','M','P'],default=['Q','M','P'])
    p.add_argument('--output',type=Path,required=True); args=p.parse_args()
    data=[]
    for day in args.dates:
        data.extend(records(day))
        print('prepared',day,flush=True)
    data.sort(key=lambda r:r['start'])
    rows=[replay(data,rule,slow) for rule in args.rules for slow in (False,True)]
    args.output.write_text(json.dumps(rows,separators=(',',':'))+'\n')
    for r in rows: print({k:v for k,v in r.items() if k!='fills'})
