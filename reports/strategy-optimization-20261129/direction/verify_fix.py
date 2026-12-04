"""Verify price, size, fees, timing and official settlement in the independent engine."""
import json
from pathlib import Path
from outcometick.backtest import Dataset,run
from verify_framework import Audit

ROOT=Path(__file__).resolve().parent


def check(file):
    rows=[json.loads(l) for l in file.read_text().splitlines()]
    orders={};markets=[];books=[]
    for r in rows:
        rid=r['rid'];stress=r['case']=='stress'
        assert r['signal']+(1000000 if stress else 250000)<min(r['fill_source'],r['fill_time'])
        assert r['fill_time']<min(r['end']*1000000,r['signal']+2000000)
        assert r['fill_price']<=r['limit'] and r['cost']<=10000000 and r['depth']>=r['qty']/1e6
        price=r['observed_ask']+(r['shock_tick'] if stress else 0)
        assert abs(price-r['fill_price']/1e6)<1e-8
        orders[rid]=('UP',r['qty']/1e6,r['limit']/1e6)
        markets.append(dict(market_id=rid,token_ids=r['tokens'],labels=['Up','Down'],
                            fee={'model':'polymarket-taker-v1','rate':r['rate']},
                            start_ts_ms=(r['end']-300)*1000,trading_end_ts_ms=r['end']*1000,
                            resolution={'outcome':'UP' if r['winner']=='yes' else 'DOWN','resolved_ts_ms':r['settled']//1000}))
        books.append(dict(event_type='book',market=rid,asset_id=r['tokens'][0],timestamp=str(r['fill_time']//1000),
                          bids=[],asks=[dict(price=str(round(price,6)),size=str(r['depth']))]))
    if not rows:return {'fills':0,'net':0}
    res=run(Audit,Dataset.from_frames(markets,books),params={'orders':orders},datasets=['book'],workers=1,fok=True)
    by_market={r['market_id']:r['pnl'] for r in res.trades}
    assert len(by_market)==len(rows)
    err=max(abs(r['pnl']/1e6-by_market[r['rid']]) for r in rows)
    assert err<.0001
    return {'fills':len(rows),'net':sum(by_market.values()),'max_abs_per_fill_difference':err}


if __name__=='__main__':
    output={f.name:check(f) for f in sorted(ROOT.glob('fix-*-fills.jsonl'))}
    (ROOT/'fix-framework-check.json').write_text(json.dumps(output,indent=2)+'\n')
    print({k:v for k,v in output.items() if v['fills']})
