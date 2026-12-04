"""Extract only full, native Up book snapshots for predetermined clock windows."""
import bisect
from collections import defaultdict
from datetime import datetime,timezone
import gzip
import json
from pathlib import Path
import re

import polars as pl

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[2]
DATA=ROOT/'data/backtest-cache/pmdata/92fb114'
CACHE=ROOT/'data/backtest-cache/optimization-20261129/calibrated'
OCT=ROOT/'data/backtest-cache/outcometick/polymarket-data-samples'
UNIT=1_000_000
REMAINING=(210,120,45)


def day_bounds(day):
    return int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp())


def pack(source,rx,bids,asks):
    if not 0<=rx-source<=3*UNIT:
        return None
    bids=sorted(((round(float(p),5),float(q)) for p,q in bids if q>0 and 0<p<1),reverse=True)
    asks=sorted((round(float(p),5),float(q)) for p,q in asks if q>0 and 0<p<1)
    if not bids or not asks or bids[0][0]>=asks[0][0]:
        return [source,rx,None,[]]
    # Retain all eligible execution levels for a one-cent price limit. For a
    # worse arrival than its own top, any omitted levels also exceed the limit
    # unless the book improved; retain full depth in that case as well.
    return [source,rx,bids[0],asks]


def august(day):
    settings=json.loads((DATA/f'gamma-settings-{day}.json').read_text())
    chain={r['slug']:r for r in json.loads((HERE.parent/'split/confirmed-settlements.json').read_text())['records']}
    contracts=ROOT/f'data/backtest-cache/optimization-20261129/fixing/{day}-contract.json'
    identities=json.loads(contracts.read_text()) if contracts.exists() else {}
    markets={}
    for slug,s,w,t in (pl.read_parquet(DATA/'markets.parquet')
                      .filter(pl.col('start_time').dt.strftime('%Y-%m-%d')==day)
                      .select('market_slug',pl.col('start_time').dt.epoch('s'),'winning_outcome',pl.col('resolved_received_at').dt.epoch('us')).iter_rows()):
        cfg=settings.get(slug,{})
        fs=cfg.get('fee_schedule',{})
        tokens=json.loads(identities[slug]['tokens']) if slug in identities else []
        if fs.get('exponent')!=1 or not fs.get('takerOnly') or not cfg.get('minimum'):
            continue
        if w is None and slug in chain:
            w=chain[slug]['winner']
            t=max(t or 0,chain[slug]['release_seconds']*UNIT)
        markets[slug]=dict(slug=slug,start=s,winner=w,settled=t,rate=fs['rate'],minimum=cfg['minimum'],tokens=tokens)
    src=pl.col('timestamp').dt.epoch('us')
    rx=pl.col('local_timestamp').dt.epoch('us')
    end=(pl.col('market_slug').str.split('-').list.last().cast(pl.Int64)+300)*UNIT
    before=(end-rx)/UNIT
    windows=pl.any_horizontal([before.is_between(left-8,left+20) for left in REMAINING])
    rows=(pl.scan_parquet(DATA/'l2'/f'date={day}/part-0.parquet').filter((pl.col('event_type')=='book')&windows)
            .select('market_slug',src.alias('src'),rx.alias('rx'),'bid_prices','bid_sizes','ask_prices','ask_sizes').collect())
    books=defaultdict(list)
    for slug,src_ts,rx_ts,bp,bq,ap,aq in rows.iter_rows():
        if slug not in markets:
            continue
        frame=pack(src_ts,rx_ts,zip(bp,bq),zip(ap,aq))
        if frame:
            books[slug].append(frame)
    return markets,books


def october(day):
    start=day_bounds(day)
    markets={}
    for line in gzip.open(next(OCT.rglob(f'BTC-5m-markets-{day}.jsonl.gz')),'rb'):
        r=json.loads(line); m=r['raw']
        if not start<=r['start_sec']<start+86400 or json.loads(m['outcomes'])!=['Up','Down'] or json.loads(m['clobTokenIds'])!=r['token_ids']:
            continue
        w=None;t=None
        if r['resolved'] and r['outcome_prices'] in (['1','0'],['0','1']) and m.get('closedTime'):
            w='yes' if r['outcome_prices'][0]=='1' else 'no'
            t=int(datetime.fromisoformat(m['closedTime']).timestamp()*UNIT)+222*UNIT
        markets[r['slug']]=dict(slug=r['slug'],start=r['start_sec'],winner=w,settled=t,rate=m['feeSchedule']['rate'],
                                minimum=m['orderMinSize'],tokens=r['token_ids'],condition=m['conditionId'])
    books=defaultdict(list)
    header=re.compile(br'^\{"slug":"(btc-updown-5m-(\d+))".*?"event_ts_ms":(\d+),"recv_ms":(\d+)')
    for line in gzip.open(next(OCT.rglob(f'BTC-5m-book-{day}.jsonl.gz')),'rb'):
        slug,start_b,_,rx=header.match(line[:400]).groups()
        before=int(start_b)+300-int(rx)/1000
        if not any(left-8<=before<=left+20 for left in REMAINING):
            continue
        slug=slug.decode()
        if slug not in markets:continue
        r=json.loads(line); p=r['payload']
        if r['asset_id']!=markets[slug]['tokens'][0] or p['market']!=markets[slug]['condition']:continue
        rows=lambda key: ((float(x['price']),float(x['size'])) for x in p[key])
        frame=pack(r['event_ts_ms']*1000,r['recv_ms']*1000,rows('bids'),rows('asks'))
        if frame:books[slug].append(frame)
    return markets,books


def first(frames, receipts,at,span):
    for i in range(bisect.bisect_left(receipts,at),len(frames)):
        src,rx,*_=frames[i]
        if rx>at+span:return None
        if src>=at:return frames[i]
    return None


def all_records(day):
    CACHE.mkdir(parents=True,exist_ok=True)
    cached=CACHE/f'{day}.json.gz'
    if cached.is_file():
        with gzip.open(cached,'rt') as f:return json.load(f)
    markets,books=october(day) if day=='2026-10-18' else august(day)
    records=[]
    for slug,m in markets.items():
        frames=sorted(books.get(slug,[]),key=lambda row:(row[1],row[0]))
        times=[r[1] for r in frames]
        for left in REMAINING:
            at=(m['start']+300-left)*UNIT
            signal=first(frames,times,at,2*UNIT)
            if not signal or signal[2] is None:continue
            i=bisect.bisect_right(times,at-15*UNIT)-1
            if i<0:continue
            older=frames[i]
            if older[2] is None or at-15*UNIT-older[0]>3*UNIT:continue
            src,rx,bid,asks=signal
            if not(.01<=bid[0]<asks[0][0]<=.99):continue
            mid=(bid[0]+asks[0][0])/2
            prev=(older[2][0]+older[3][0][0])/2
            limit=min(round(asks[0][0]+.01,5),.99)
            arrivals=[]
            for seconds in (1,3):
                later=first(frames,times,rx+seconds*UNIT,2*UNIT)
                arrivals.append(None if later is None else dict(source=later[0],receipt=later[1],asks=later[3]))
            records.append(dict(**m,day=day,left=left,at=rx,signal_source=src,bid=bid[0],ask=asks[0][0],
                                mid=mid,trend=mid-prev,bid_size=bid[1],ask_size=asks[0][1],
                                limit=limit,initial=asks,arrivals=arrivals))
    with gzip.open(cached,'wt') as f:json.dump(records,f,separators=(',',':'))
    print(day,len(records),'of',len(markets)*3,'fixed observations',flush=True)
    return records
