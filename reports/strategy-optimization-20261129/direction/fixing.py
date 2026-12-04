"""Independent last-12-second direction study on timestamped L2 and oracle feeds."""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
from decimal import Decimal
import gzip
from heapq import heappush, heappop
import json
import math
from pathlib import Path
import polars as pl

from fix_inputs import CACHE,DST
from polybot2other.direction_candidate import closing_twap, final_seconds_limit, high_fixing_limit
from polybot2other.copy_market import fee_for
from polybot2other.tail_market import units,cost

HERE=Path(__file__).resolve().parent
UNIT=1000000


def coin_cost(q,p,rate):
    gross=cost(p,q)
    return gross,fee_for(q,p,(Decimal(str(rate)),1))


def load_oracle(day, channel):
    df=pl.read_parquet(CACHE/channel/f'date={day}/BTCUSD.parquet').select(
        pl.col('observationsTimestamp').dt.epoch('s'),
        pl.col('receiveMicrosecondTimestamp').dt.epoch('us'),
        pl.col('price').cast(pl.Float64)/1e18).sort('receiveMicrosecondTimestamp')
    ticks={}
    for s,r,p in df.iter_rows():
        ticks.setdefault(s,(r,p))
    return ticks


def l2_rows(day):
    # Replay the 45 seconds before expiry, waiting for a full L2 snapshot first.
    # Every snapshot resets all levels; deltas replace their price-level size.
    slug=pl.col('market_slug')
    src=pl.col('timestamp').dt.epoch('us')
    rx=pl.col('local_timestamp').dt.epoch('us')
    end=(slug.str.split('-').list.last().cast(pl.Int64)+300)*1000000
    q=pl.scan_parquet(CACHE/'l2'/f'date={day}/part-0.parquet').filter(
        (rx>=end-45000000)&(rx<end)&(src<end)&pl.col('event_type').is_in(['book','price_change']))
    data=q.select(slug,src.alias('source'),rx.alias('receipt'),'event_type','bid_prices','bid_sizes',
                  'ask_prices','ask_sizes','pc_side','pc_price','pc_size','best_bid','best_ask').sort(
                      ['market_slug','receipt','source'],maintain_order=True).collect()
    for (rid,),df in data.group_by('market_slug',maintain_order=True):
        yield rid, df.drop('market_slug').iter_rows()


def quotes(rows,end):
    bids={};asks={};latest=-1;ready=False
    out=[]
    for src,rx,kind,bp,bq,ap,aq,sd,px,qty,bb,ba in rows:
        if src<latest or rx<src:continue
        latest=src
        if kind=='book':
            bids={round(v,4):q for v,q in zip(bp,bq) if q>0}
            asks={round(v,4):q for v,q in zip(ap,aq) if q>0}
            ready=True
        elif ready:
            levels=bids if sd=='BUY' else asks
            key=round(px,4)
            if qty>0:levels[key]=qty
            else:levels.pop(key,None)
        if not ready or rx<end-15000000:continue
        # Explicit best ask on individual deltas is the venue's authoritative top.
        # A missing or unknown top is an unusable quote at this receive time.
        ask=ba if kind=='price_change' and ba is not None else min(asks,default=None)
        bid=bb if kind=='price_change' and bb is not None else max(bids,default=None)
        ok=ask and 0<ask<1 and (not bid or bid<ask) and asks.get(round(ask,4),0)>0
        out.append((rx,src,ask if ok else 0.,asks[round(ask,4)] if ok else 0.))
    return out


def visible_spot_window(spot, stamp, at):
    # The source archive skips occasional seconds. A known previous observation
    # may cover at most two seconds, otherwise the entire decision is unusable.
    previous=None
    result=[]
    for j in range(stamp-181,stamp+1):
        item=spot.get(j)
        if item is not None and item[0]<=at:
            previous=j,item[1]
        if j<stamp-179:
            continue
        if previous is None or j-previous[0]>2:
            return None
        result.append(previous[1])
    return result


def market_signal(start,books,spot,twap,rate,high,ticks):
    end=start+300
    if start not in twap or not books:return None,'no_open_or_book'
    times=[r[0] for r in books]
    for left in range(8 if high else 12,0,-1):
        t=end-left;at=t*UNIT
        i=bisect_right(times,at)-1
        if i<0:continue
        rx,src,ask,size=books[i]
        if not ask or not 0<=at-src<=3000000 or not 0<=at-rx<=3000000:continue
        if twap[start][0]>at:continue
        # The latest tick available on both channels at the decision timestamp.
        for s in range(t,t-4,-1):
            if s not in twap or twap[s][0]>at:continue
            if s not in spot or spot[s][0]>at:
                continue
            window=visible_spot_window(spot,s,at)
            if window is None:
                continue
            proj=closing_twap(twap[start][1],twap[s][1],end-s,window)
            tick=.01
            if high:
                for receipt,new_tick in ticks:
                    if receipt>at:
                        break
                    tick=new_tick
                limit=high_fixing_limit(twap[start][1],proj,window[-1],end-s,ask,tick)
            else:
                limit=final_seconds_limit(twap[start][1],proj,ask,rate)
            if limit:
                return dict(signal=at,ask=ask,aq=size,limit=units(limit),shock_tick=tick,
                            target=twap[start][1],twap=twap[s][1],stamp=s,mark=proj.mark,
                            sigma=proj.sigma,p=proj.up),'sent'
            break
    return None,'no_signal'


def arrival(signal,books,end,stress):
    route=1000000 if stress else 250000
    begin=signal['signal']+route
    expire=min(end*UNIT,signal['signal']+2000000)
    for rx,src,ask,size in books:
        if rx<=begin or src<=begin:continue
        if rx>=expire:break
        if rx-src>3000000:continue
        if not ask:return None,'no_executable_ask'
        px=units(ask)+(units(signal.get('shock_tick',.01)) if stress else 0)
        if px>signal['limit']:return None,'price_reject'
        if units(size)<signal['qty']:return None,'depth_reject'
        if cost(px,signal['qty'])<UNIT:return None,'minimum_notional'
        return (rx,src,px,size,ask),'fill'
    return None,'no_arrival_before_expiry'


def aug_markets(day):
    df=pl.read_parquet(CACHE/'markets.parquet').filter(pl.col('start_time').dt.strftime('%Y-%m-%d')==day).select(
        'market_slug',pl.col('start_time').dt.epoch('s'),'winning_outcome',pl.col('resolved_received_at').dt.epoch('us'))
    cfg=json.loads((DST/f'{day}-contract.json').read_text())
    out={}
    for rid,start,winner,seen in df.iter_rows():
        m=cfg.get(rid)
        if not m or not valid(m):continue
        prices=json.loads(m['prices'])
        if winner and prices!=(['1','0'] if winner=='yes' else ['0','1']):
            raise AssertionError((rid,winner,prices))
        out[rid]=(start,winner,seen,m)
    return out


def valid(m):
    return (m['config']['twapEnabled'] and m['config']['twapLookbackSeconds']==60 and
            m['source'].endswith('/btc-usd-twap-60s-streams') and json.loads(m['sides'])==['Up','Down']
            and m['enabled'] and m['fee']['exponent']==1)


def prepare_daily(day,markets,books,spot,twap,high=False,grids=None):
    records=[];counts=Counter(markets=len(markets))
    for rid,book in books:
        if rid not in markets:continue
        start,w,seen,config=markets[rid];rate=config['fee']['rate'];end=start+300
        if start in twap and end in twap and w:
            counts['crosschecks']+=1
            counts['direction_disagrees']+=bool((twap[end][1]>=twap[start][1])!=(w=='yes'))
        sig,why=market_signal(start,book,spot,twap,rate,high,(grids or {}).get(rid,[]))
        counts[why]+=1
        if not sig:continue
        # Policy's minimum notional applies at decision ask and actual arrival ask.
        sig['qty']=units(max(float(config['min']),math.ceil(100/sig['ask']-1e-8)/100))
        gross,fee=coin_cost(sig['qty'],sig['limit'],rate)
        sig['reserve']=gross+fee
        sig.update(rid=rid,day=day,rate=rate,end=end,winner=w,settled=seen,condition=config['condition'],
                   tokens=json.loads(config['tokens']))
        if sig['reserve']>10*UNIT or units(sig['aq'])<sig['qty']:counts['initial_depth_or_budget']+=1;continue
        sig['arrivals']={}
        for label,stress in [('base',False),('stress',True)]:
            out,status=arrival(sig,book,end,stress)
            sig['arrivals'][label]=[out,status]
        records.append(sig)
    return records,dict(counts)


def simulate(records,case):
    cash=100*UNIT;holds={};returns=[];rows=[];orders=Counter();pnl_total=peak=dd=0
    for s in sorted(records,key=lambda r:r['signal']):
        while returns and returns[0][0]<=s['signal']:
            _,rid,revenue=heappop(returns)
            cash+=revenue;holds.pop(rid)
        if cash<s['reserve']:orders['cash_reject']+=1;continue
        arrival,status=s['arrivals'][case]
        orders['intents']+=1;orders[status]+=1
        if not arrival:continue
        rx,source,px,aq,original=arrival
        assert (s['signal'] < source < s['end']*UNIT and
                s['signal'] < rx < s['end']*UNIT and px<=s['limit'] and aq>=s['qty']/UNIT)
        gross,fee=coin_cost(s['qty'],px,s['rate']);basis=gross+fee
        assert basis<=s['reserve'] and basis<=cash
        cash-=basis;holds[s['rid']]=basis
        pnl=None;revenue=None
        if s['winner'] and s['settled']:
            assert s['settled']>=s['end']*UNIT
            revenue=s['qty'] if s['winner']=='yes' else 0
            heappush(returns,(s['settled'],s['rid'],revenue))
            pnl=revenue-basis
        rows.append({**{k:v for k,v in s.items() if k!='arrivals'},'case':case,
                     'fill_time':rx,'fill_source':source,'observed_ask':original,'depth':aq,
                     'fill_price':px,'cost':basis,'fee':fee,'pnl':pnl})
    while returns:
        _,rid,revenue=heappop(returns)
        cash+=revenue;holds.pop(rid)
    settled=sorted((r for r in rows if r['pnl'] is not None),key=lambda r:r['settled'])
    for r in settled:
        pnl_total+=r['pnl'];peak=max(peak,pnl_total);dd=max(dd,peak-pnl_total)
    assert cash+sum(holds.values())==100*UNIT+pnl_total
    return dict(net=pnl_total/UNIT,fees=sum(r['fee'] for r in rows)/UNIT,cost=sum(r['cost'] for r in rows)/UNIT,
                wins=sum(r['pnl']>0 for r in settled),settled=len(settled),orders=orders,
                cash=cash/UNIT,unsettled_cost=sum(holds.values())/UNIT,drawdown=dd/UNIT),rows


def results(label,daily):
    all_records=[];stats={}
    for d,(records,counts) in daily.items():
        stats[d]=counts;all_records.extend(records)
    out={'coverage':stats}
    for case in ('base','stress'):
        total,rows=simulate(all_records,case)
        total['days']={d:{'fills':len(dr),'settled':sum(r['pnl'] is not None for r in dr),
                          'net':sum((r['pnl'] or 0) for r in dr)/UNIT,
                          'fees':sum(r['fee'] for r in dr)/UNIT}
                       for d in daily for dr in [[r for r in rows if r['day']==d]]}
        out[case]=total
        (HERE/f'fix-{label}-{case}-fills.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows))
    (HERE/f'fix-{label}.json').write_text(json.dumps(out,indent=2)+'\n')
    print(label,{k:(out[k]['settled'],out[k]['net'],out[k]['fees']) for k in ('base','stress')},flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('stage',choices=['dev','test','oct','high-dev','high-test','high-oct'])
    a=parser.parse_args()
    if a.stage in ('oct','high-oct'):
        from fixing_oct import external_day
        results(a.stage,{'2026-10-18':external_day(high=a.stage=='high-oct')})
    else:
        days=['2026-08-14'] if a.stage.endswith('dev') else [
            f'2026-08-{d}' for d in (range(19,22) if a.stage=='high-test' else range(15,19))]
        high=a.stage.startswith('high')
        all_days={}
        for day in days:
            markets=aug_markets(day)
            spot=load_oracle(day,'chainlink_streams');twap=load_oracle(day,'chainlink_streams_twap60s')
            book=((rid,quotes(raw,(markets[rid][0]+300)*UNIT)) for rid,raw in l2_rows(day) if rid in markets)
            grids=defaultdict(list)
            if high:
                changes=pl.scan_parquet(CACHE/'l2'/f'date={day}/part-0.parquet').filter(
                    pl.col('event_type')=='tick_size_change').select('market_slug',
                    pl.col('local_timestamp').dt.epoch('us'),'new_tick_size').sort('local_timestamp').collect()
                for rid,receipt,new_tick in changes.iter_rows():
                    grids[rid].append((receipt,float(new_tick)))
            all_days[day]=prepare_daily(day,markets,book,spot,twap,high,grids)
            print(day,all_days[day][1],flush=True)
        results(a.stage,all_days)
