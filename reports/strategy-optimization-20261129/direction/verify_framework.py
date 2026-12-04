"""Independently settle the frozen FOK fills using OutcomeTick."""
import argparse
from collections import defaultdict
import gzip
import json
from pathlib import Path
from outcometick import Strategy, Order
from outcometick.backtest import Dataset, run
import numpy as np

THIS=Path(__file__).resolve().parent
NOV=THIS.parents[1]/'strategy-backtest-20261128/btc/direction-input.jsonl.gz'
EXTERNAL=THIS.parents[2]/'data/backtest-cache/optimization-20261129/external-direction/direction-input.jsonl.gz'


class Audit(Strategy):
    def on_market_open(self,context,market):
        self.market=market.market_id
        self.sent=False

    def on_book(self,context,event):
        if self.sent:
            return None
        self.sent=True
        side,qty,limit=self.p['orders'][self.market]
        return Order(side=side,size=qty,limit=limit,tif='fok')


def audit(trades, snapshot, rate):
    by_id={r['rid']:r for r in trades}
    expected={rid:r['pnl']/1e6 for rid,r in by_id.items()}
    markets=[]
    books=[]
    orders={}
    for row in map(json.loads,gzip.open(snapshot)):
        kind,rid,*fields=row
        if rid not in by_id:
            continue
        r=by_id[rid]
        if kind=='m':
            start,end,cond,up,down,winner,settled=fields
            markets.append(dict(market_id=rid, token_ids=[up,down],labels=['Up','Down'],
                                start_ts_ms=start*1000,trading_end_ts_ms=end*1000,
                                fee={'model':'polymarket-taker-v1','rate':rate},
                                resolution={'outcome':winner.upper(),'resolved_ts_ms':r['settle_ms']}))
            orders[rid]=(('UP','DOWN')[r['side']],r['qty']/1e6,r['limit']/1e6)
        elif fields[0]==r['fill_ms']:
            book=fields[-1][r['side']]
            assert book[5]>r['signal_ms'] and book[6]>r['signal_ms']
            bid,bids,ask,asks=book[:4]
            audit_px=ask+(float(book[7]) if r['case']=='stress' else 0.)
            assert abs(r['fill_price']/1e6-audit_px)<1e-6
            books.append(dict(event_type='book',market=rid,asset_id=next(x for x in markets if x['market_id']==rid)['token_ids'][r['side']],
                              timestamp=str(fields[0]),bids=[dict(price=str(bid),size=str(bids))],
                              asks=[dict(price=str(round(audit_px,6)),size=str(asks))]))
    assert len(orders)==len(books)==len(trades)
    if not trades:
        return None
    result=run(Audit,Dataset.from_frames(markets,books),params={'orders':orders},datasets=['book'],workers=1,fok=True)
    actual={r['market_id']:r['pnl'] for r in result.trades}
    assert set(actual)==set(expected)
    max_err=max(abs(actual[r]-v) for r,v in expected.items())
    assert max_err<.0001
    return dict(fills=len(actual),framework_net=round(sum(actual.values()),7),
                max_dollar_difference_per_fill=round(max_err,7))


def main():
    out={}
    for name in ('dev','test','external','lob-dev'):
        p=THIS/f'{name}-fills.jsonl'
        groups=defaultdict(list)
        for r in map(json.loads,p.read_text().splitlines()):
            groups[(r['rule'],r['case'])].append(r)
        out[name]={}
        for (rule,case),trades in sorted(groups.items()):
            out[name][f'{rule}-{case}']=audit(trades,EXTERNAL if name=='external' else NOV,.07 if name=='external' else .05)
    (THIS/'framework-check.json').write_text(json.dumps(out,indent=2)+'\n')
    print(out['test'],out['external'])

if __name__=='__main__':
    main()
