"""Closed-loop replay that reserves cash until the next independent L1 quote."""
from collections import Counter
from heapq import heappush, heappop
import json
from statistics import median
from direction import main_input, normalize, summarize, verify, CUT
from polybot2other.split_ledger import SplitLedger, SCALE
from polybot2other.copy_market import fee_for
from polybot2other.tail_market import cost
from export import END

def main(settlement_rows=None):
    markets,ticks=main_input()
    sim=SplitLedger(':memory:',start_ms=0)
    for rid,m in markets.items():
        sim.db.execute('insert into markets values(?,?,?,?,?,?,NULL)',
                       (rid,m['condition'],m['start'],m['end'],m['up'],m['down']))
    pending={}
    expires=[]
    intents={}
    attempted=Counter()
    waits=[]
    low_cash=100*SCALE

    def release_expired(now):
        while expires and expires[0][0]<now:
            _,rid=heappop(expires)
            o=pending.pop(rid,None)
            if o:
                sim._money('direction',o['reserved'])
                attempted['no_new_quote_within_10s']+=1

    for at,kind,rid,payload in ticks:
        release_expired(at)
        if kind:
            sim.settle(rid,payload,at)
            continue
        target,stamp,ref,n,wins,both=payload
        if rid in intents:continue
        books={side:normalize(values,at) for side,values in zip(('Up','Down'),both)}
        if rid in pending:
            o=pending[rid]
            book=books[o['side']]
            if not book or not(o['at']<book['source']<=at and o['at']<book['received']<=at):continue
            # First independently sourced and observed valid quote, no second chance.
            pending.pop(rid)
            sim._money('direction',o['reserved'])
            price,size=book['asks'][0]
            waits.append(at-o['at'])
            if price>o['limit'] or size<o['qty'] or o['qty']<book['minimum']:
                attempted['limit_or_depth_reject']+=1
                continue
            gross=cost(price,o['qty'])
            fee=fee_for(o['qty'],price,book['fee'])
            if gross<SCALE or gross+fee>o['reserved']:
                attempted['minimum_notional_or_budget_reject']+=1
                continue
            sim._money('direction',-gross-fee)
            sim.db.execute("insert into holdings values('direction',?,?,?,?)",(rid,o['side'],o['qty'],gross+fee))
            sim._log('direction',rid,at,'BUY','下一份独立报价按原限价足量成交',side=o['side'],px=price,
                     qty=o['qty'],gross=gross,fee=fee)
            intents[rid]=dict(side=o['side'],at=at,qty=o['qty']/SCALE,
                              book=both[int(o['side']=='Down')],limit=o['limit']/SCALE,cost=(gross+fee)/SCALE)
            attempted['filled']+=1
            low_cash=min(low_cash,sim._cash('direction'))
            continue
        sig=dict(reference_ms=stamp,reference_price=ref,target_price=target,
                 seconds_left=markets[rid]['end']-stamp//1000,samples=n,up_wins=wins)
        sim._direction(markets[rid],books,sig,at,10*SCALE)
        fill=sim.db.execute("select * from log where arm='direction' and slug=? and action='BUY'",(rid,)).fetchone()
        if fill:
            # Production books its intended top-level taker fill immediately. Preserve
            # its cash debit as a reservation, keeping both its calibration candidate
            # and its one-attempt-per-market gate while removing the provisional fill.
            reserved=fill['gross']+fill['fee']
            sim.db.execute("delete from holdings where arm='direction' and slug=?",(rid,))
            sim.db.execute("delete from log where id=?",(fill['id'],))
            price=books[fill['side']]['asks'][0][0]
            pending[rid]=dict(at=at,side=fill['side'],reserved=reserved,qty=fill['qty'],limit=price)
            heappush(expires,(min(at+10000,markets[rid]['end']*1000-1),rid))
            attempted['sent']+=1
            low_cash=min(low_cash,sim._cash('direction'))
    release_expired(END*1000)
    results=list(map(dict,sim.db.execute("select * from results where arm='direction' and fills>0")))
    assert attempted['sent']==sum(v for k,v in attempted.items() if k!='sent')+len(pending)
    if settlement_rows is not None:
        settlement_rows.extend(results)
    net=summarize(results)
    basis=sim.db.execute("select coalesce(sum(basis),0) from holdings where arm='direction'").fetchone()[0]
    cash=sim._cash('direction')/SCALE
    reserved=sum(o['reserved'] for o in pending.values())/SCALE
    assert abs(100+net['net']-cash-basis/SCALE-reserved)<.00001
    out=dict(orders=dict(attempted),minimum_cash_over_run=low_cash/SCALE,ending_cash=cash,
             remaining_reserved=reserved,remaining_cost_basis=basis/SCALE,settled=net,
             open_positions=len(intents)-len(results),median_new_quote_delay_ms=median(waits),
             holdout=summarize([r for r in results if markets[r['slug']]['start']>=CUT]),
             framework_fill_verification=verify(markets,ticks,intents,results))
    sim.close()
    return out

if __name__=='__main__':
    print(json.dumps(main(),indent=2))
