"""Independently verify filled orders against the original delayed full depth."""
import json
import sys
from pathlib import Path
from outcometick.backtest import Dataset,run
from records import HERE,UNIT,all_records
from study import TEST, min_qty, order_fill, qualifying
sys.path.insert(0,str(HERE.parent/'direction'))
from verify_framework import Audit


def check(rows,market_rows,stress):
    if not rows:return dict(fills=0)
    books=[];orders={};markets=[];expected={}
    for row in rows:
        rid=row['slug']
        r=market_rows[(rid,row['at'])]
        arrival=r['arrivals'][int(stress)]
        assert min(arrival['source'],arrival['receipt'])>=r['at']+(3 if stress else 1)*UNIT
        if not r['winner'] or not r['settled']:continue
        orders[rid]=('UP',row['qty'],row['limit'])
        markets.append(dict(market_id=rid,token_ids=r['tokens'],labels=['Up','Down'],
                     start_ts_ms=r['start']*1000,trading_end_ts_ms=(r['start']+300)*1000,
                     fee={'model':'polymarket-taker-v1','rate':r['rate']},
                     resolution={'outcome':r['winner'].upper() if r['winner'] not in ('yes','no') else ('UP' if r['winner']=='yes' else 'DOWN'),
                                 'resolved_ts_ms':r['settled']//1000}))
        books.append(dict(event_type='book',market=rid,asset_id=r['tokens'][0],timestamp=str(arrival['receipt']//1000),
                          bids=[],asks=[[round(px+(.01 if stress else 0.),5),size] for px,size in arrival['asks']
                                        if px+(.01 if stress else 0.)<1]))
        expected[rid]=row['pnl']
    res=run(Audit,Dataset.from_frames(markets,books),params={'orders':orders},datasets=['book'],workers=1,fok=True)
    actual={t['market_id']:t['pnl'] for t in res.trades}
    assert actual.keys()==expected.keys(),(len(actual),len(expected))
    diffs=[abs(v-actual[k]) for k,v in expected.items()]
    assert max(diffs,default=0)<.00011,max(diffs)
    return dict(fills=len(expected),uncrosschecked_pending=len(rows)-len(expected),framework_net=round(sum(actual.values()),7),
                max_per_fill_abs_error=round(max(diffs,default=0),7))


if __name__=='__main__':
    out={}
    for label,days in [('test',TEST),('october',['2026-10-18'])]:
        rows={(r['slug'],r['at']):r for d in days for r in all_records(d)}
        ac=json.loads((HERE/f'{label}-trades.json').read_text())
        out[label]={key:check(trades,rows,key.startswith('stress')) for key,trades in ac.items()}
        # The policy can correctly abstain on every market. Independently check
        # the executable training/diagnostic cohort using the actual ladder.
        for stress in (False,True):
            eligible=qualifying(list(rows.values()),int(stress))
            by_time={}
            for left in (210,120,45):
                reference=[]
                for r in eligible:
                    if r['left']!=left:continue
                    qty=min_qty(r)
                    gross,fee,_=order_fill(r,qty,int(stress))
                    pnl=(qty if r['winner']=='yes' else 0)-(gross+fee)/UNIT
                    reference.append(dict(slug=r['slug'],at=r['at'],limit=r['limit'],qty=qty,pnl=pnl))
                by_time[str(left)]=check(reference,rows,stress)
            # These hypothetical observations overlap; their PnL is not a portfolio.
            out[label]['reference_fok_'+('stress' if stress else 'base')]=by_time
    (HERE/'framework-check.json').write_text(json.dumps(out,indent=2)+'\n')
    print(out)
