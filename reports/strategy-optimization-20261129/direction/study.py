"""Causal five-minute BTC strategy replay. See protocol.md for locked rules."""
import argparse
import csv
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import gzip
import json
import math
from pathlib import Path
from statistics import median

from polybot2other.direction_candidate import closing_twap, candidate_intent, book_pressure_intent
from polybot2other.copy_market import fee_for
from polybot2other.split_ledger import book_time_valid
from polybot2other.tail_market import cost, units

THIS = Path(__file__).resolve().parent
INPUT = THIS.parents[1]/'strategy-backtest-20261128'/'btc'/'direction-input.jsonl.gz'
BJ = timezone(timedelta(hours=8))
UNIT=1000000


def day(stamp):
    return datetime.fromtimestamp(stamp/1000, BJ).date().isoformat()


def load(period, snapshots, spot, micro=False):
    markets, ticks = {}, []
    for raw in gzip.open(snapshots):
        kind,rid,*r=json.loads(raw)
        if kind=='m':
            start,end,condition,up,down,winner,settle=r
            if day(start*1000) not in period:
                continue
            markets[rid]=(start,end)
            if winner:
                ticks.append((math.ceil(settle*1000),1,rid,winner))
        elif rid in markets:
            at,target,stamp,p,n,wins,books=r
            remain=markets[rid][1]-stamp//1000
            if micro or 0<remain<=61:
                ticks.append((at,0,rid,(target,stamp,p,n,wins,books)))
    spot_ticks={}
    for stamp,receipt,p in csv.reader(line.decode() for line in gzip.open(spot)):
        stamp=int(stamp)
        if day(stamp) in period:
            spot_ticks[stamp//1000]=(float(receipt),float(p))
    return markets,sorted(ticks),spot_ticks


def check_books(books, at):
    result=[]
    for book in books:
        if book:
            bid,bq,ask,aq,minimum,src,recv,tick=book
            if (book_time_valid(dict(source_ms=src,received_ms=recv),at) and
                0 < bid < ask < 1 and min(bq,aq,minimum,float(tick))>0):
                result.append(book)
                continue
        result.append(None)
    return result


def project(target, published, stamp, left, at, spots):
    if not 15<=left<=60:
        return None
    latest=stamp//1000
    window=[]
    for i in range(latest-179,latest+1):
        # Do not reconstruct an absent feed sample using a tick received later.
        item = spots.get(i)
        if not item or item[0]>at:
            return None
        window.append(item[1])
    return closing_twap(target,published,left,window)


def run(data,rule,stress,fee_rate,events=None):
    markets,ticks,spots=data
    rows, pending, held, attempted = [], {}, {}, set()
    cash=100*UNIT
    curve=peak=dd=0
    reasons=Counter()
    previous={}
    def fail(rid,reason):
        nonlocal cash
        cash+=pending.pop(rid)['reserved']
        reasons[reason]+=1
    for at,kind,rid,payload in ticks:
        for waiting in list(pending):
            if at > pending[waiting]['expires']:
                fail(waiting,'expired')
        if kind==1:
            if rid in held:
                o=held.pop(rid)
                payout=o['qty'] if payload==('Up','Down')[o['side']] else 0
                cash+=payout
                pnl=payout-o['cost']
                curve+=pnl
                peak=max(peak,curve)
                dd=max(dd,peak-curve)
                rows.append({**o,'pnl':pnl,'won':payout>0,'winner':payload,'settle_ms':at})
            continue
        target,stamp,p,n,wins,rawbooks=payload
        if rid in attempted and rid not in pending:
            continue
        books=check_books(rawbooks,at)
        if rid in pending:
            o=pending[rid]
            b=books[o['side']]
            earliest=o['signal_ms']+(5000 if stress else 0)
            if not b or not earliest<b[5]<=at or not earliest<b[6]<=at:
                continue
            price=units(b[2])+(units(b[7]) if stress else 0)
            if price>o['limit'] or units(b[3])<o['qty'] or o['qty']<units(b[4]):
                fail(rid,'limit_or_depth')
                continue
            gross=cost(price,o['qty'])
            fee=fee_for(o['qty'],price,(Decimal(str(fee_rate)),1))
            if gross<UNIT or gross+fee>o['reserved']:
                fail(rid,'size_or_funds')
                continue
            cash+=o['reserved']-gross-fee
            held[rid]={**pending.pop(rid),'fill_ms':at, 'fill_source_ms':b[5],'fill_receipt_ms':b[6],
                       'available_quantity':b[3],'original_arrival_ask':b[2],'fill_price':price,
                       'fee':fee,'cost':gross+fee,'gross':gross}
            reasons['filled']+=1
            continue
        left=markets[rid][1]-stamp//1000
        if not 0<=at-stamp<=4000:
            continue
        if rule in ('D','E','F'):
            prior=previous.get(rid)
            previous[rid]=books[0]
            order=book_pressure_intent(rule,at/1000-markets[rid][0],books[0],prior)
        else:
            projection=project(target,p,stamp,left,at,spots) if rule!='A' else None
            order=candidate_intent(rule,left,target,projection,n,wins,books,fee_rate)
        if not order:
            continue
        attempted.add(rid)
        side,limit=order
        limit=units(limit)
        qty=units(max(5,books[side][4]))
        reserved=cost(limit,qty)+fee_for(qty,limit,(Decimal(str(fee_rate)),1))
        if reserved>min(cash,10*UNIT) or units(books[side][3])<qty:
            reasons['signal_depth_or_cash']+=1
            continue
        pending[rid]=dict(rid=rid,day=day(markets[rid][0]*1000),side=side,qty=qty,reserved=reserved,
                          limit=limit,signal_ms=at,expires=min(at+10000,markets[rid][1]*1000-1))
        cash-=reserved
        reasons['sent']+=1
    for rid in list(pending):
        fail(rid,'expired')
    open_cost=sum(o['cost'] for o in held.values())
    assert cash+open_cost==100*UNIT+curve
    assert sum(r['pnl'] for r in rows)==curve and reasons['filled']==len(held)+len(rows)
    if events is not None:
        events.extend(rows)
    def totals(rs):
        return {'settled':len(rs),'wins':sum(o['won'] for o in rs),'net':sum(o['pnl'] for o in rs)/UNIT,
                'cost':sum(o['cost'] for o in rs)/UNIT,'fees':sum(o['fee'] for o in rs)/UNIT}
    return {**totals(rows),'drawdown':dd/UNIT,'cash':cash/UNIT,'open_cost':open_cost/UNIT,
            'open_positions':len(held),'orders':dict(reasons),
            'daily':{d:totals([r for r in rows if r['day']==d]) for d in sorted(set(day(s*1000) for s,_ in markets.values()))}}


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('stage',choices=['dev','test','external'])
    p.add_argument('rules',nargs='*', default=[])
    p.add_argument('--snapshots',type=Path,default=INPUT)
    p.add_argument('--spot',type=Path,default=THIS/'spot.csv.gz')
    p.add_argument('--fees',type=float,default=.05)
    args=p.parse_args()
    days={'dev':['2026-11-24','2026-11-25','2026-11-26'],'test':['2026-11-27','2026-11-28'],
          'external':['2026-10-18','2026-10-19']}[args.stage]
    micro=bool(args.rules) and all(rule in ('D','E','F') for rule in args.rules)
    data=load(days,args.snapshots,args.spot,micro)
    output={}
    trades=[]
    rules=args.rules or (['A','B','C'] if args.stage=='dev' else [])
    if not rules:
        p.error('specify the rule previously selected on dev data')
    for rule in rules:
        output[rule]={}
        for stress in (False,True):
            key='stress' if stress else 'base'
            rows=[]
            output[rule][key]=run(data,rule,stress,args.fees,rows)
            trades.extend(dict(rule=rule,case=key,**r) for r in rows)
    prefix='lob-' if micro else ''
    (THIS/f'{prefix}{args.stage}.json').write_text(json.dumps(output,indent=2)+'\n')
    (THIS/f'{prefix}{args.stage}-fills.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in trades))
    print({r:{s:(o['settled'],o['net'],o['fees']) for s,o in cases.items()} for r,cases in output.items()})
