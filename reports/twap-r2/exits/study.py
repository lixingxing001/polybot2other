"""Replay R1, selectively admitting profitable or loss-taking sells on subsequent real books."""
from bisect import bisect_left, bisect_right
from contextlib import ExitStack, closing
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[3]
sys.path.insert(0,str(ROOT/'scripts'))
from replay_twap import BOOKS, SPOT, FLAGS, load_events, load_spot, book_from_row, local_time
from polybot2other.twap_ledger import TwapLedger, sweep, SCALE, units
from polybot2other.split_ledger import _book
from polybot2other.twap_feed import forecast


def executable(ledger,market,books,model,now,mode):
    if mode=='original' or 'p_up' not in model:
        return model
    state=ledger.db.execute("SELECT shares,basis,side,books FROM rounds WHERE slug=?",
                            (market['slug'],)).fetchone()
    if not state or not state['shares']:return model
    side=state['side']
    book=_book(books[market[side.lower()]],now)
    if book is None:return model
    used=json.loads(state['books']).get(side,{}).get('used',{})
    book['bids']=[(px,max(0,size-used.get(str(px),0))) for px,size in book['bids']]
    p=model['p_up'] if side=='Up' else 1-model['p_up']
    sale=sweep(book,side,units(p),False,0,state['shares'])
    if sale and ((sale.net*state['shares']>=state['basis']*sale.qty)!=(mode=='only_profit')):
        return {'reason':'本组继续持有'}
    return model


def run():
    markets,events=load_events(BOOKS)
    time,ticks=load_spot(SPOT,FLAGS)
    with ExitStack() as stack:
        accounts={name:stack.enter_context(closing(TwapLedger(':memory:')))
                  for name in ('original','only_profit','only_loss')}
        for at,kind,slug,value in events:
            market=markets[slug]
            if kind:
                for ledger in accounts.values():ledger.settle(market,value,at)
                continue
            target,pair=value
            books={market[k]:book_from_row(row) for k,row in zip(('up','down'),pair)}
            lo=bisect_left(time,at-1868000)
            hi=bisect_right(time,at)
            model=forecast(target,market['end'],at,ticks[lo:hi])
            for mode,ledger in accounts.items():
                ledger.observe(market,books,executable(ledger,market,books,model,at,mode),at)
        keys='slug,at_ms,side,qty,gross,fee'
        buys=[list(map(tuple,db.db.execute("SELECT "+keys+" FROM trades WHERE action='BUY' ORDER BY id")))
              for db in accounts.values()]
        assert len(buys[0])==1001 and buys[0]==buys[1]==buys[2]
        results={}
        for mode,ledger in accounts.items():
            account=ledger.snapshot(events[-1][0])['account']
            byday={}
            for row in ledger.db.execute("SELECT slug,pnl FROM trades WHERE pnl IS NOT NULL"):
                day=local_time(int(row['slug'].rsplit('-',1)[1])*1000)[:10]
                byday[day]=byday.get(day,0)+row['pnl']
            results[mode]={**account,'days':{d:n/SCALE for d,n in byday.items()}}
        assert results['original']['realized']==-608.17631
        return results


if __name__=='__main__':
    results=run()
    Path(__file__).with_name('results.json').write_text(json.dumps(results,indent=2)+'\n')
    for k,row in results.items():print(k,row['entries'],row['early_exits'],row['realized'],row['fees'])
