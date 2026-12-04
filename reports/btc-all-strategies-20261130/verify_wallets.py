"""Reprice the reported fills from archived ladders and reconcile the 30 independent ledgers."""
import argparse
from collections import defaultdict
from decimal import Decimal
import gzip
import json
import math
from pathlib import Path

from books import BOOKS, HERE, PREVIOUS, SOURCE


def read_json(path):
    with (gzip.open(path,'rt') if path.suffix == '.gz' else path.open()) as f:
        return json.load(f)


def close(a,b,tolerance=.000003):
    assert abs(a-b)<=tolerance,(a,b)


def floor(value,decimals):
    scale=10**decimals
    return math.floor(value*scale+1e-8)/scale


def metrics(name, trades, events, cash):
    net=sum((Decimal(str(x)) for x in trades),Decimal(0))
    by_time=defaultdict(Decimal)
    for at,pnl in events:
        by_time[at]+=Decimal(str(pnl))
    close(float(sum(by_time.values())),float(net),.00015)
    close(cash,1000+float(net),.00015)
    balance=peak=Decimal(1000)
    drawdown=Decimal(0)
    for at in sorted(by_time):
        balance+=by_time[at]
        peak=max(peak,balance)
        drawdown=max(drawdown,peak-balance)
    return dict(name=name,entries=len(trades),wins=sum(x>0 for x in trades),
        net=float(net),cash=cash,realized_drawdown=float(drawdown))


def check_order(record,book,prior, *, budget=20, available=None):
    action=record['action']
    assert min(book[5:7]) >= record['submitted_at']*1000 and max(book[5:7]) <= record['matched_at']*1000+.001
    if 'arrival_source_ms' in record:
        close(book[5],record['arrival_source_ms']);close(book[6],record['arrival_received_ms'])
    assert record['matched_at']>=record['submitted_at']+1 and record['fee_exponent']==1
    # All archived contracts here have the exchange's linear Crypto fee exponent.
    remaining = floor(budget/(1+record['fee_rate']),2) if action=='BUY' else floor(available,2)
    raw=book[8 if action=='BUY' else 9]
    levels=tuple(map(tuple,raw))
    key=record['round_id'],record['side'],action
    last,used=prior.get(key,((),{}))
    if levels!=last or (action=='BUY' and 'fills' in record):
        used={}
    if action=='BUY':
        record['_available_asks']=[(p,max(0.,size/2-used.get(p,0.))) for p,size in levels
                                   if p<=record['limit_price']+1e-8 and size/2>used.get(p,0.)]
    taken=[]
    for p,size in levels:
        if (p>record['limit_price']+1e-8 if action=='BUY' else p<record['limit_price']-1e-8):
            break
        shares=floor(min(max(0.,size/2-used.get(p,0.)),remaining/p if action=='BUY' else remaining),6)
        if shares<=0:
            continue
        fee=round(shares*record['fee_rate']*(p*(1-p))**record['fee_exponent'],6)
        notional=round(shares*p,6)
        taken.append((p,shares,fee, round(notional+(fee if action=='BUY' else -fee),6)))
        used[p]=used.get(p,0.)+shares
        remaining-=shares*p if action=='BUY' else shares
        if remaining<=.000001:
            break
    prior[key]=levels,used
    if 'fills' in record:
        assert len(taken)==len(record['fills'])
        for (p,q,fee,cash),match in zip(taken,record['fills']):
            for left,right in zip((p,q,fee,cash),(match['price'],match['shares'],match['fee'],match['cash_spent'])):
                close(left,right)
    shares=sum(x[1] for x in taken)
    close(shares,record['filled_shares'])
    close(sum(x[2] for x in taken),record['fee'])
    close(sum(x[3] for x in taken),record['cash'])
    return len(taken)


def framework_buys(orders,books,labels):
    from framework import ConfirmAtBook, Dataset, run as simulate
    markets=[];frames=[];requested={};expected={}
    for i,o in enumerate(orders):
        key=str(i);rid=o['round_id'];at=o['matched_at'];side=o['side']
        book=books[rid,int(at*1000),side]
        start=int(rid.rsplit('-',1)[1])*1000
        winner,settled=labels[rid]
        ids=[key+'u',key+'d']
        markets.append(dict(market_id=key,token_ids=ids,labels=['Up','Down'],start_ts_ms=start,
            trading_end_ts_ms=start+300000,fee=dict(model='polymarket-taker-v1',rate=o['fee_rate']),
            resolution=dict(outcome=winner.upper(),resolved_ts_ms=math.ceil(settled*1000))))
        frames.append(dict(event_type='book',market=key,asset_id=ids[int(side=='Down')],timestamp=str(int(at*1000)),
            bids=[dict(price=str(book[0]),size=str(book[1]/2))],
            asks=[dict(price=str(p),size=str(q)) for p,q in o['_available_asks']]))
        requested[key]=(side.upper(),o['filled_shares'],o['limit_price'])
        expected[key]=((o['filled_shares'] if side==winner else 0)-o['cash'],o['fee'])
    replay=simulate(ConfirmAtBook,Dataset.from_frames(markets,frames),params=dict(orders=requested),
                    datasets=['book'],workers=1,fok=True)
    seen=set();largest=0.
    for trade in replay.trades:
        key=trade['market_id']
        assert key not in seen and trade['how']=='settled'
        seen.add(key)
        net,fee=expected[key]
        error=max(abs(trade['pnl']-net),abs(trade['fees']-fee))
        assert error < .000025,(key,error)
        largest=max(largest,error)
    assert seen==expected.keys()
    return dict(engine='outcometick',filled_buys_checked=len(seen),largest_usd_difference=largest)


def run(dir,*,use_framework=False):
    roster=read_json(HERE/'roster.json')
    formal=[(row,read_json(dir/(row['key']+'.json.gz'))) for row in roster['formal']
            if not row.get('candidate_key') and row['key']!='MAIN_R1_ADAPTIVE_PAPER_V1']
    league=read_json(dir/'league.json.gz')
    portfolio=read_json(dir/'r1.json')
    counts={a['calendar_markets'] for row,a in formal};assert len(counts)==1
    n=counts.pop();assert n==portfolio['calendar'] and n in (864,2304)
    assert {a['frames'] for row,a in formal}=={300*n}
    assert all(a['observed_markets']==n and a['rule']['stake_dollars']==20 and a['initial_balance']==1000 for row,a in formal)
    labels={}
    for line in gzip.open(SOURCE/'direction-input.jsonl.gz','rt'):
        record=json.loads(line)
        if record[0]=='m':
            labels[record[1]]=tuple(record[-2:])
    if n==2304:
        for line in gzip.open(PREVIOUS/'nov-labels.jsonl.gz','rt'):
            _,_,_,_,winner,at=record=json.loads(line)
            labels[record[0]]=(winner,at)
    assert len(labels)==n
    needing=set()
    def order_key(o):
        return o['round_id'],int(o['matched_at']*1000),o['side']
    for row,a in formal:
        needing.update((t['round_id'],int(t['arrival']*1000),t['side']) for t in a['trades'])
    for a in league.values():
        needing.update(order_key(o) for o in a['orders'])
    books={}
    for file in sorted(BOOKS.glob('2026-*T*.gz')):
        if '2026-11' in file.name and n!=2304:
            continue
        for line in gzip.open(file,'rt'):
            rid,t,up,down=json.loads(line)
            for side,book in (('Up',up),('Down',down)):
                if (rid,t,side) in needing:
                    assert book and (rid,t,side) not in books
                    books[rid,t,side]=book
    assert books.keys()==needing
    results={}; fill_count=0;all_buys=[]
    for row,a in formal:
        prior={};trades=a['trades']
        for t in trades:
            winner,at=labels[t['round_id']]
            assert t['status']=='SETTLED' and t['winner']==winner and t['settled_at']>=at
            assert t['requested_cash']==20 and t['stake']<=20 and t['confirm']>=t['submitted']+12
            close(t['shares'] if t['side']==winner else 0.,t['payout'])
            close(t['payout']-t['stake'],t['pnl'])
            o=dict(round_id=t['round_id'],side=t['side'],action='BUY',submitted_at=t['submitted'],
                matched_at=t['arrival'],fee_rate=t['fee_rate'],fee_exponent=1,limit_price=t['limit'],
                filled_shares=t['shares'],fee=t['fee'],cash=t['stake'])
            fill_count+=check_order(o,books[order_key(o)],prior)
            all_buys.append(o)
        close(sum(t['pnl'] for t in trades),a['realized'],.00015)
        results[row['key']]=metrics(row['name'],[t['pnl'] for t in trades],[(t['settled_at'],t['pnl']) for t in trades],a['cash'])
    for row in roster['league']:
        a=league[row['key']];assert a['name']==row['name']
        own=defaultdict(list)
        for o in a['orders']:
            own[o['round_id']].append(o)
        old={}; expected=[]; gains=[]
        assert len(own)==len(a['positions'])
        for p in a['positions']:
            rid=p['round_id'];winner,settled=labels[rid]
            orders=own[rid];buy=orders[0]; assert buy['action']=='BUY' and buy['cash']<=20
            qty,basis=buy['filled_shares'],buy['cash']
            close(qty,p['bought_shares']);close(basis,p['cost'])
            fill_count+=check_order(buy,books[order_key(buy)],old)
            all_buys.append(buy)
            proceeds=0.;fees=buy['fee']
            for sell in orders[1:]:
                assert sell['action']=='SELL' and sell['side']==p['side']
                fill_count+=check_order(sell,books[order_key(sell)],old,available=qty)
                spent=sell['filled_shares']
                assert 0<spent<=qty+.000001
                remaining=round(qty-spent,6)
                realized_cost=basis if remaining==0 else round(basis*spent/qty,6)
                gain=round(sell['cash']-realized_cost,6)
                expected.append((sell['matched_at'],rid,gain))
                qty,basis=remaining,round(basis-realized_cost,6)
                fees+=sell['fee'];proceeds+=sell['cash']
            if qty>0:
                assert p['closed_at']==settled
                pay=qty if p['side']==winner else 0.
                expected.append((settled,rid,round(pay-basis,6)));proceeds+=pay
            close(proceeds,p['proceeds']);close(proceeds-buy['cash'],p['pnl']);close(fees,p['fees'])
            gains.append(p['pnl'])
        assert sorted(expected)==sorted(tuple(e) for e in a['events']),row['key']
        close(sum(gains),a['realized'],.00015)
        results[row['key']]=metrics(a['name'],gains,[(t,pnl) for t,rid,pnl in expected],a['cash'])
    key=portfolio['key']
    trades=portfolio['trades']
    if not trades:
        choices=read_json(dir/'r1-choices.json.gz')
        assert choices['stats']['calendar']==n and not any(c['candidate_key'] for c in choices['choices'])
    results[key]=metrics(portfolio['name'],[t['pnl'] for t in trades],[(t['settled_at'],t['pnl']) for t in trades],portfolio['cash'])
    wanted={s.get('candidate_key',s['key']) for s in roster['formal']+roster['league']}
    assert len(results)==30 and set(results)==wanted
    assert all(s['cash'] >= 0 and 0 <= s['wins'] <= s['entries'] for s in results.values())
    audit=framework_buys(all_buys,books,labels) if use_framework else {}
    if use_framework:
        assert audit['filled_buys_checked']==sum(s['entries'] for s in results.values())
    return dict(initial_balance_usd=1000, opening_budget_usd=20, visible_depth_fraction=.5,
        minimum_fill_delay_seconds=1, markets=n, markets_with_fresh_books=formal[0][1]['ready_with_both_sides'],framework=audit,
        frames=formal[0][1]['frames'], matched_ladder_levels_checked=fill_count,
        strategies=dict(sorted(results.items(),key=lambda kv:-kv[1]['net'])))


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('dir',type=Path,nargs='?',default=HERE)
    parser.add_argument('--framework',action='store_true')
    args=parser.parse_args()
    output=run(args.dir,use_framework=args.framework)
    (args.dir/'results.json').write_text(json.dumps(output,ensure_ascii=False,indent=2)+'\n')
    print(output['markets'],len(output['strategies']),output['matched_ladder_levels_checked'])
