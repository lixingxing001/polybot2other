"""Adapt paired full OutcomeTick L2 snapshots and as-of Oracle ticks to study.py."""
import argparse
import csv
from collections import Counter
from datetime import datetime
import gzip
import json
from pathlib import Path


def produce(archive, destination):
    stats=Counter()
    def source(pattern):
        paths=list(archive.rglob(pattern))
        if len(paths)!=1: raise ValueError(paths)
        return paths[0]
    twap={int(r['feed_ts_ms'])//1000:(float(r['value']),int(r['recv_ms'])) for r in csv.DictReader(
        gzip.open(source('BTCUSD-twap60s-prices-2026-10-18.csv.gz'),'rt'))}
    destination.mkdir(exist_ok=True,parents=True)
    with gzip.open(source('BTCUSD-prices-2026-10-18.csv.gz'),'rt') as fi, gzip.open(destination/'spot.csv.gz','wt') as fo:
        for r in csv.DictReader(fi): fo.write(f"{r['feed_ts_ms']},{r['recv_ms']},{r['value']}\n")
    markets={}
    for line in gzip.open(source('BTC-5m-markets-2026-10-18.jsonl.gz')):
        m=json.loads(line);raw=m['raw']
        if raw.get('resolutionSource') and 'twap' not in raw['resolutionSource'].lower(): continue
        if json.loads(raw['outcomes'])!=['Up','Down'] or not raw['feesEnabled'] or raw['feeSchedule']['rate']!=.07 or raw['feeSchedule']['exponent']!=1: continue
        settle=None;winner=None
        if m['resolved'] and m['outcome_prices'] in (['1','0'],['0','1']):
            winner='Up' if m['outcome_prices']==['1','0'] else 'Down'
            settle=max(datetime.fromisoformat(raw[k]).timestamp() for k in ('updatedAt','closedTime'))
        markets[m['slug']]=(m['start_sec'],m['end_sec'],m['condition_id'],*m['token_ids'],winner,settle,
                            float(raw['orderMinSize']),int(m['strike_value'])/1e18 if m.get('strike_value') else None)
    # Group only full L2 updates of both legs under the same source timestamp.
    pairs={}
    frames={}
    for line in gzip.open(source('BTC-5m-book-2026-10-18.jsonl.gz')):
        row=json.loads(line); rid=row['slug'];m=markets.get(rid)
        if not m or row['asset_id'] not in m[3:5]:continue
        source_ms=int(row['event_ts_ms']); received=int(row['recv_ms'])
        if not m[0]*1000<=source_ms<m[1]*1000-10000 or received<m[0]*1000 or received>=m[1]*1000-10000:continue
        if row['payload']['market']!=m[2] or not row['payload']['bids'] or not row['payload']['asks']:continue
        bid=max((float(l['price']),float(l['size'])) for l in row['payload']['bids'])
        ask=min((float(l['price']),float(l['size'])) for l in row['payload']['asks'])
        k=(rid,source_ms)
        legs=pairs.setdefault(k,[None,None])
        side=int(row['asset_id']==m[4])
        if legs[side]:continue
        # Dynamic tick size changes are not present in this snapshot archive.
        # One-cent grid for quotes in the strategy's entry region 50-95c.
        legs[side]=[*bid,*ask,m[7],source_ms,received,.01]
        if None in legs: continue
        at=max(b[6] for b in legs)
        if max(b[6] for b in legs)-min(b[6] for b in legs)>100:continue
        if at-source_ms>3000:continue
        frame_key=(rid,at//5000)
        if frame_key not in frames or frames[frame_key][0]>at:frames[frame_key]=(at,legs)
    hist=[]
    for m in markets.values():
        if m[0] not in twap or m[1] not in twap or not m[5] or not m[8]:continue
        op=twap[m[0]];cl=twap[m[1]];win='Up' if cl[0]>=op[0] else 'Down'
        if abs(op[0]-m[8])<.01 and win==m[5]:
            hist.append((m[0],m[1],max(op[1],cl[1],m[6]*1000)))
    with gzip.open(destination/'direction-input.jsonl.gz','wt') as out:
        def emit(row):out.write(json.dumps(row,separators=(',',':'))+'\n')
        for rid,m in sorted(markets.items()):emit(['m',rid,*m[:7]])
        for (rid,_),(at,b) in sorted(frames.items(),key=lambda t:t[1][0]):
            m=markets[rid]
            if m[0] not in twap or twap[m[0]][1]>at:continue
            target=twap[m[0]][0]
            for stamp in range(at//1000,at//1000-5,-1):
                if stamp in twap and twap[stamp][1]<=at and timestamp_fresh(stamp,at):break
            else:continue
            if not 0<m[1]-stamp<=61:continue
            offset=stamp-m[0];px=twap[stamp][0]
            # No Nov development data before this public sample; up to 288 rounds
            # of the requested last 48h are present. Require >=60 as usual.
            n=w=0
            for s,e,known in hist:
                if not (m[0]-48*3600<=s<m[0] and known<=at):continue
                past=twap.get(s+offset)
                if not past or past[1]>at:continue
                n+=1;w+=int(px*twap[e][0]/past[0]>=target)
            emit(['q',rid,at,target,stamp*1000,px,n,w,b]);stats['frames']+=1
            stats['enough_history']+=int(n>=60)
    stats.update(markets=len(markets),prior_validation_records=len(hist),paired_5sec_slots=len(frames))
    print(dict(stats))


def timestamp_fresh(stamp,at):
    return 0<=at-stamp*1000<=4000


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('archive',type=Path)
    p.add_argument('destination',type=Path)
    a=p.parse_args();produce(a.archive,a.destination)
