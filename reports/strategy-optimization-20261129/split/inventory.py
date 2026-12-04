"""Causal pre-open complete-set inventory rebalance, with independent maker evidence."""
import argparse
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

import polybot2other.split_candidate as model
from polybot2other.split_candidate import can_post, fill_quantities, SECOND
import replay
from replay import daily_data, slug_day

HERE = Path(__file__).parent
TRAIN = [f'2026-08-{n}' for n in range(14, 19)]
TEST = ['2026-08-19', '2026-08-20']
QTY = 5
COST = 5.01


@dataclass(frozen=True)
class InventoryRule:
    initial_mills: int
    cancel_offset_seconds: int


def quote(m, rule, stress):
    if m.minimum > QTY or not m.maker_fee_zero:
        return None
    delay = (3 if stress else 1)*SECOND
    cancel_delay = (2 if stress else 0)*SECOND
    first_cancel = m.start + rule.cancel_offset_seconds*SECOND + cancel_delay
    second_cancel = m.start + 30*SECOND + cancel_delay
    first_limit = rule.initial_mills
    submit = next((now for now in range(m.start-300*SECOND, first_cancel-delay, 3*SECOND)
                   if can_post(m.top_at(now), now, first_limit)), None)
    if submit is None:
        return None
    pos = {'slug':m.slug, 'opened_us':submit, 'sold_up':0., 'sold_down':0.,
           'first_up':0., 'first_down':0., 'proceeds':0., 'rebalance_quantity':0.}
    live = submit + delay
    if not can_post(m.top_at(live), live, first_limit):
        return pos
    u,d = fill_quantities(m.tape, live, first_cancel, first_limit, QTY)
    fee = .01 if stress else 0.
    pos.update(first_up=u, first_down=d, sold_up=u, sold_down=d, proceeds=(u+d)*(first_limit/1000-fee))
    ack = first_cancel + delay
    known = [t for t in m.tape if t.receipt <= ack]
    known_u, known_d = fill_quantities(known, live, first_cancel, first_limit, QTY)
    if abs(known_u-known_d)+1e-9 < m.minimum:
        return pos
    side = 'no' if known_u>known_d else 'yes'
    # No shorting even if a delayed exchange execution has not been delivered.
    remaining = QTY-(d if side=='no' else u)
    qty = min(abs(known_u-known_d),remaining)
    if qty+1e-9 < m.minimum:
        return pos
    for now in range(ack, second_cancel-delay, 3*SECOND):
        top = m.top_at(now)
        if not can_post(top,now,1000):
            continue
        bid = top.bid if side=='yes' else 1000-top.ask
        limit = max(1010-first_limit, (bid+19)//10*10)
        if limit >= 1000:
            continue
        top_at_arrival = m.top_at(now+delay)
        if not can_post(top_at_arrival, now+delay, 1000):
            return pos
        arrival_bid = top_at_arrival.bid if side=='yes' else 1000-top_at_arrival.ask
        if arrival_bid >= limit:
            return pos
        up, down = fill_quantities(m.tape,now+delay,second_cancel,limit,qty)
        sold = up if side=='yes' else down
        pos.update(rebalance_quantity=sold,rebalance_price=limit/1000,rebalance_side=side)
        pos['sold_up' if side=='yes' else 'sold_down']+=sold
        pos['proceeds']+=sold*(limit/1000-fee)
        return pos
    return pos


def run_account(markets, rule, stress, detailed=False):
    events = []
    for m in markets:
        pos=quote(m,rule,stress)
        if pos is None:
            continue
        events.append((pos['opened_us'],1,m.slug,pos,m))
        if m.winner in ('yes','no') and m.settled and m.settled>pos['opened_us']:
            events.append((m.settled,0,m.slug,pos,m))
    cash = realized_equity = peak = 100.
    dd=0.
    outstanding={}
    rows=[]
    counts=Counter()
    by_day=defaultdict(float)
    for timestamp,kind,slug,pos,m in sorted(events):
        if kind:
            if cash+1e-9<COST:
                counts['cash_skip']+=1
                continue
            cash-=COST
            outstanding[slug]=pos
            rows.append(pos)
            counts['entered']+=1
            up,down=pos['sold_up'],pos['sold_down']
            counts['with_trades']+=int(up+down>0)
            counts['two_sides']+=int(up>0 and down>0)
            counts['one_side']+=int((up>0)!=(down>0))
            counts['rebalanced']+=int(pos['rebalance_quantity']>0)
        elif slug in outstanding:
            outstanding.pop(slug)
            sold=pos['sold_up'] if m.winner=='yes' else pos['sold_down']
            credit=pos['proceeds']+QTY-sold
            pnl=credit-COST
            cash+=credit
            realized_equity+=pnl
            peak=max(peak,realized_equity)
            dd=max(dd,peak-realized_equity)
            pos.update(settled_us=timestamp,winner=m.winner,official_pnl=round(pnl,6))
            by_day[slug_day(m.start)]+=pnl
    lo=hi=cash
    for pos in outstanding.values():
        sales=pos['proceeds']
        up,down=pos['sold_up'],pos['sold_down']
        lo+=sales+QTY-max(up,down)
        hi+=sales+QTY-min(up,down)
    result=dict(rule=asdict(rule),stress=stress,markets=len(markets),**counts,pending=len(outstanding),
                official_net=round(realized_equity-100,6),terminal_net_bounds=[round(lo-100,6),round(hi-100,6)],
                cash=round(cash,6),realized_max_drawdown=round(dd,6),
                daily_official_net={d:round(v,6) for d,v in sorted(by_day.items())})
    if detailed:
        result['rows']=rows
    return result


def digest():
    sha=hashlib.sha256()
    for path in (Path(__file__),HERE/'inventory-protocol.md',Path(model.__file__),Path(replay.__file__)):
        sha.update(path.read_bytes())
    return sha.hexdigest()


def run(root, stage):
    if stage=='train':
        markets=[m for d in TRAIN for m in daily_data(root,d)]
        results=[]
        for price in (520,550):
            for cancel in (-30,-10):
                rule=InventoryRule(price,cancel)
                a,b=[run_account(markets,rule,s) for s in (False,True)]
                score=min(a['terminal_net_bounds'][0],b['terminal_net_bounds'][0])
                results.append(dict(rule=asdict(rule),base=a,stress=b,score=score))
        selected=max(results,key=lambda r:(min(r['base']['with_trades'],r['stress']['with_trades'])>=20,
                                            r['score'],-r['rule']['initial_mills'],-r['rule']['cancel_offset_seconds']))
        replay.write('inventory-train.json',results)
        replay.write('inventory-frozen.json',dict(train=TRAIN,test=TEST,rule=selected['rule'],score=selected['score'],
                                                   sha256=digest()))
        print(selected['rule'],selected['score'])
    else:
        frozen=json.loads((HERE/'inventory-frozen.json').read_text())
        if digest()!=frozen['sha256']:
            raise RuntimeError('Changed after freeze')
        markets=[m for d in TEST for m in daily_data(root,d)]
        rule=InventoryRule(**frozen['rule'])
        out=[run_account(markets,rule,s,True) for s in (False,True)]
        replay.write('inventory-test.json',out)
        print([{k:v for k,v in r.items() if k!='rows'} for r in out])

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('root',type=Path)
    p.add_argument('stage',choices=('train','test'))
    args=p.parse_args()
    run(args.root,args.stage)
