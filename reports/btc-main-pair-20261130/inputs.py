"""Time-ordered replay inputs. Resolution labels are exposed only to the settlement scheduler."""
from bisect import bisect_left,bisect_right
from collections import Counter,defaultdict
import csv
from dataclasses import dataclass
import gzip
import json
from pathlib import Path

from polybot2other.models import MarketRound
from polybot2other.optimized_reference import SPOT,TWAP
from polybot2other.shared_market_inputs import MarketInputs,reference_error
from october import HERE,SOURCE,CACHE


def read(path):
    with gzip.open(path,'rt') as f:
        for line in f:
            yield json.loads(line)


class History:
    """Historical points first become visible at their saved receipt, including backfilled points."""
    def __init__(self,rows):
        self.rows=sorted(rows)
        self.stamps=[r[0] for r in self.rows]
        self.clock=0

    def points(self,channel,start,end):
        assert channel==SPOT and end<=self.clock+1
        lo,hi=bisect_left(self.stamps,start),bisect_right(self.stamps,end)
        return [(s,p) for s,rec,p in self.rows[lo:hi] if rec<=self.clock]


@dataclass(frozen=True)
class Contract:
    start:int
    cond:str
    up:str
    down:str
    rate:float
    exponent:float
    minimum:float
    winner:str
    receipt:float


def frame(slug,m,at,target,ready,references,books):
    market=MarketRound(slug,'BTC',m.start,m.start+300,target or 0,
                       condition_id=m.cond,up_token=m.up,down_token=m.down,slug=slug)
    latest={}
    for channel,ref in zip((SPOT,TWAP),references):
        if ref and all(isinstance(v,(int,float)) and v>0 for v in ref[:3]):
            value,source,received,fresh=ref
            # Out-of-order capture cannot be used before source or receipt.
            fresh=bool(fresh and source<=at*1000 and received<=at*1000)
            ready=ready and fresh
            latest[channel]=dict(price=value,source_ms=source,received_ms=received,fresh=fresh)
        else:
            ready=False
    reference=dict(latest=latest,ready=bool(ready),protocol_verified=bool(ready))
    spot=latest.get(SPOT,{})
    price=dict(chainlink=spot.get('price'),chainlink_updated_ms=spot.get('source_ms'))
    quotes={}
    for side,token,b in zip(('Up','Down'),(m.up,m.down),books):
        if not b or any(v is None for v in b[:8]):
            continue
        bid,bq,ask,aq,minimum,s,rec,tick=b[:8]
        if (max(s,rec)>at*1000+.001 or not 0<bid<=ask<1 or not min(aq,bq,minimum)>0):
            continue
        assert float(minimum)==float(m.minimum)
        depth=b[8] if len(b)>8 else [(ask,aq)]
        assert depth and abs(depth[0][0]-ask)<1e-7 and abs(depth[0][1]-aq)<1e-6
        quotes[side]=dict(best_bid=bid,bid_size=bq,best_ask=ask,ask_size=aq,min_order_size=minimum,
                          source_ms=s,updated_at_ms=s,received_ms=rec,tick_size=str(tick),token_id=token,
                          asks=[dict(price=p,size=q) for p,q in depth],bids=[dict(price=bid,size=bq)])
    return MarketInputs(market,reference,price,quotes,at,'archive',reference_error(market,reference,at))


class November:
    def __init__(self):
        official=json.loads((HERE/'nov-official.json').read_bytes())
        self.markets={}
        for slug,cond,up,down,winner,rec in read(HERE/'nov-labels.jsonl.gz'):
            gc,tokens,gw,rate,exp,minimum=official[slug]
            assert (gc.lower(),tokens,gw)==(cond.lower(),dict(Up=up,Down=down),winner)
            start=int(slug.rsplit('-',1)[1])
            assert rec>=start+300 and slug not in self.markets
            self.markets[slug]=Contract(start,cond,up,down,rate,exp,minimum,winner,rec)
        assert len(self.markets)==len(official)==1440
        self.history=History(read(HERE/'nov-references.jsonl.gz'))
        self.observations=defaultdict(dict)
        for typ,slug,*fields in read(HERE/'nov-frames.jsonl.gz'):
            m=self.markets[slug]
            if typ=='m':
                start,end,cond,up,down=fields
                assert (start,end,cond.lower(),up,down)==(m.start,m.start+300,m.cond.lower(),m.up,m.down)
                continue
            at,target,ready,refs,quotes=fields
            if not m.start<=at<m.start+300:
                continue
            previous=self.observations[slug].setdefault(at,fields)
            assert previous==fields

    def stream(self):
        for slug,m in sorted(self.markets.items()):
            for at,target,ready,refs,quotes in sorted(self.observations[slug].values()):
                self.history.clock=at*1000
                yield frame(slug,m,at,target,ready,refs,quotes)


class October:
    def __init__(self):
        o=json.loads((SOURCE/'official.json').read_bytes())
        self.markets={}
        for typ,slug,*r in read(SOURCE/'direction-input.jsonl.gz'):
            if typ!='m':
                continue
            start,end,cond,up,down,winner,rec=r
            d=o[slug]
            assert d['condition'].lower()==cond.lower() and [up,down]==d['tokens']
            assert d['sides'][d['outcome_prices'].index('1')]==winner and rec>=end
            self.markets[slug]=Contract(start,cond,up,down,d['fees']['rate'],d['fees']['exponent'],d['minimum'],winner,rec)
        assert len(self.markets)==864
        self.official=o
        self.history=History(())
        self.checks=[]

    def stream(self, paths=None, *, chronological=False):
        verified=False
        prior_end=None
        paths=paths if paths is not None else SOURCE.glob('2026-10-*/*/oracle.csv.gz')
        for path in (paths if chronological else sorted(paths,key=lambda p:(p.parent.parent.name,p.parent.name))):
            stamp=path.parent.parent.name+'T'+path.parent.name
            with gzip.open(path,'rt') as f:
                rows=[(float(r['received_ms']),int(r['source_ms']),r['channel'],float(r['exact_price']),int(r['snapshot'])) for r in csv.DictReader(f)]
            rows.sort()
            index={SPOT:{},TWAP:{}}
            for rec,s,c,p,snap in rows:
                index[c].setdefault(s,(rec,p))
            self.history=History((s,rec,p) for s,(rec,p) in index[SPOT].items())
            contracts=json.loads((path.parent/'official.json').read_bytes())
            first=min(self.markets[slug].start for slug in contracts)
            if prior_end is not None and first!=prior_end:
                verified=False
                self.checks.clear()
            prior_end=max(self.markets[slug].start+300 for slug in contracts)
            quotes=defaultdict(dict)
            for slug,t,up,down in read(CACHE/(stamp+'.gz')):
                quotes[slug][t]=(up,down)
            pos=0
            latest={}
            high={}
            for slug in sorted(contracts):
                m=self.markets[slug]
                opening=index[TWAP].get(m.start*1000)
                if opening:
                    rec,op=opening
                    self.checks.append((max(rec/1000,m.receipt),abs(op-self.official[slug]['official_open'])<=.01))
                for sec in range(m.start,m.start+300):
                    t=sec*1000
                    while pos<len(rows) and rows[pos][0]<=t:
                        rec,s,c,p,snap=rows[pos]
                        pos+=1
                        if s>high.get(c,0):
                            high[c]=s
                            if not snap:
                                latest[c]=(p,s,rec)
                    past=[x for x in self.checks if x[0]<=sec]
                    if past:
                        verified=max(past)[1]
                        self.checks=[x for x in self.checks if x[0]>sec]
                    ref=[]
                    for c in (SPOT,TWAP):
                        tick=latest.get(c)
                        ref.append([*tick,0<=t-tick[1]<=4000 and 0<=t-tick[2]<=2500] if tick else None)
                    target=opening[1] if opening and opening[0]<=t else 0
                    self.history.clock=t
                    yield frame(slug,m,sec,target,verified,ref,quotes[slug].get(t,(None,None)))
