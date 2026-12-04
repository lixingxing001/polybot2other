"""Independently match and settle the replay's confirmed quantities against the archived arrival ladders."""
import argparse
from collections import defaultdict
import gzip
import json
import math
from pathlib import Path
from outcometick import Strategy,Order
from outcometick.backtest import Dataset,run
from october import HERE,CACHE,SOURCE


class ConfirmAtBook(Strategy):
    def on_market_open(self,ctx,market):
        self.key=market.market_id
        self.sent=False

    def on_book(self,ctx,event):
        if self.sent:
            return
        self.sent=True
        side,qty,limit=self.p['orders'][self.key]
        return Order(side=side,size=qty,limit=limit,tif='fok')


def lines(path):
    with gzip.open(path,'rt') as f:
        for line in f:
            yield json.loads(line)


def crosscheck(result_dir=HERE):
    expected=defaultdict(list)
    for dataset in ('oct','nov'):
        for path in sorted(result_dir.glob(f'{dataset}-*s.json.gz')):
            result=json.load(gzip.open(path))
            for trade in result['trades']:
                expected[dataset,trade['round_id'],trade['arrival'],trade['side']].append((path.name.split('.')[0],trade))
    if not expected:
        raise ValueError(f'No filled trades found in {result_dir}')
    books={}
    for path in sorted(CACHE.glob('2026-10-*.gz')):
        for slug,t,up,down in lines(path):
            for side,book in (('Up',up),('Down',down)):
                key='oct',slug,t/1000,side
                if key in expected:books[key]=book
    for tag,slug,*rest in lines(HERE/'nov-frames.jsonl.gz'):
        if tag!='f':continue
        for side,book in zip(('Up','Down'),rest[-1]):
            key='nov',slug,rest[0],side
            if key in expected:books[key]=book
    assert expected.keys()==books.keys()
    metadata={'oct':{},'nov':{}}
    for typ,slug,*x in lines(SOURCE/'direction-input.jsonl.gz'):
        if typ=='m':metadata['oct'][slug]=(x[-2],x[-1])
    for slug,cond,up,down,winner,receipt in lines(HERE/'nov-labels.jsonl.gz'):
        metadata['nov'][slug]=(winner,receipt)
    markets,frames,orders,checks=[],[],{},{}
    for key,trades in expected.items():
        dataset,slug,at,side=key
        book=books[key]
        bid,bsize,ask,size,minimum,source,received,tick=book[:8]
        depth=book[8] if len(book)>8 else [(ask,size)]
        winner,resolved=metadata[dataset][slug]
        for scenario,t in trades:
            assert min(source,received)>=1000*t['submitted'] and max(source,received)<=1000*at+.001
            mid=f"{scenario}-{slug}-{t['id']}"
            tokens=[mid+'u',mid+'d'] # each confirmed position is repriced in isolation
            start=int(slug.rsplit('-',1)[1])*1000
            markets.append(dict(market_id=mid,token_ids=tokens,labels=['Up','Down'],start_ts_ms=start,
                                trading_end_ts_ms=start+300000,fee={'model':'polymarket-taker-v1','rate':t['fee_rate']},
                                resolution=dict(outcome=winner.upper(),resolved_ts_ms=math.ceil(resolved*1000))))
            frames.append(dict(event_type='book',market=mid,asset_id=tokens[int(side=='Down')],timestamp=str(math.ceil(at*1000)),
                               bids=[dict(price=str(bid),size=str(bsize/2))],
                               asks=[dict(price=str(p),size=str(q/2)) for p,q in depth]))
            orders[mid]=[side.upper(),t['shares'],t['limit']]
            checks[mid]=(scenario,t)
    results=run(ConfirmAtBook,Dataset.from_frames(markets,frames),params=dict(orders=orders),datasets=['book'],workers=1,fok=True)
    actual=results.trades
    assert len(actual)==len(checks),(len(actual),len(checks))
    groups=defaultdict(lambda:{'fills':0,'net':0.,'max_trade_difference':0.,'max_fee_difference':0.})
    ids=set()
    for row in actual:
        mid=row['market_id']
        assert mid not in ids and row['how']=='settled'
        ids.add(mid)
        scenario,t=checks[mid]
        g=groups[scenario]
        diff=abs(row['pnl']-t['pnl'])
        fee_diff=abs(row['fees']-t['fee'])
        assert max(diff,fee_diff)<0.000025,(mid,diff,fee_diff)
        g['fills']+=1
        g['net']+=row['pnl']
        g['max_trade_difference']=max(g['max_trade_difference'],diff)
        g['max_fee_difference']=max(g['max_fee_difference'],fee_diff)
    return groups


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--result-dir',type=Path,default=HERE)
    args=parser.parse_args()
    out=crosscheck(args.result_dir)
    print(out)
    (args.result_dir/'framework-check.json').write_text(json.dumps(out,indent=2,sort_keys=True)+'\n')
