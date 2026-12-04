"""Walk-forward prediction of a recorded, 25-second, two-IOC round trip."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
import pickle

import numpy as np

from polybot2other.twap_ledger import CONFIRM_MS, INTENT_TTL_MS, MODEL_AGE_MS, ROUND_CAP, SCALE, SIDES, refreshed_book, sweep
from replay_twap import BEIJING, book_from_row

HERE = Path(__file__).resolve().parent
FREEZE = int(datetime.fromisoformat('2026-11-26T00:00:00+08:00').timestamp()*1000)
END = FREEZE + 86_400_000
PREDICT_EDGE = .03
HORIZON = 25_000
MIN_TRAIN = 96
RIDGE = np.array([1, 5, 5, 5, 5, 5, 5, 5, 5], dtype=float)


def stamp(x):
    return datetime.fromtimestamp(x/1000, BEIJING).isoformat(timespec='seconds')


class Round:
    def __init__(self, market, records, label):
        self.market = market
        self.rows = records
        self.label = label
        self.books = []
        self.inputs = {}
        self.orders = {}
        previous = [{}, {}]
        for i, (at, _, q, base, extended, source, remaining, pair) in enumerate(records):
            try:
                parsed = [refreshed_book(book_from_row(raw), old, at) for raw,old in zip(pair,previous)]
                books = [book for book,state in parsed]
                previous = [state for book,state in parsed]
            except (ValueError, ArithmeticError, TypeError):
                self.books.append(None)
                continue
            self.books.append(books)
            if extended is None or not 0 <= at - source <= MODEL_AGE_MS:
                continue
            until_close = market['end']*1000 - at
            if not 50_000 <= until_close <= 240_000:
                continue
            for side, book in enumerate(books):
                buy = sweep(book, SIDES[side], 0, True, ROUND_CAP, require_edge=False)
                if not buy:
                    continue
                sell = sweep(book, SIDES[side], 0, False, 0, buy.qty, require_edge=False)
                if not sell:
                    continue
                sign = 1-2*side
                midpoint = q if side == 0 else 1-q
                center = 4*midpoint*(1-midpoint)
                _, gap, spot, quotes, pressure = extended
                x = (1, sign*(q-.5)*2, until_close/150_000-1,
                     sign*gap, sign*spot, sign*quotes, sign*pressure,
                     sign*spot*center, sign*quotes*center)
                friction = buy.net/buy.qty - sell.net/sell.qty
                self.inputs[i,side] = (x,friction,buy)
        self.times = [rec[0] for rec in records]

    def confirm(self, i, side):
        now = self.times[i]
        old = self.books[i][side]['source']
        for j in range(i+1, len(self.times)):
            if self.times[j]-now > INTENT_TTL_MS:
                break
            if self.books[j]:
                book = self.books[j][side]
                if book['source'] > max(old,now) and book['received'] >= now+CONFIRM_MS:
                    return j
        return None

    def buy(self, i, side):
        key = (i,side)
        if key not in self.orders:
            j = self.confirm(i,side)
            if j is None:
                self.orders[key] = (None,None)
            else:
                order = self.inputs[key][2]
                receipt = sweep(self.books[j][side], SIDES[side], 0, True, ROUND_CAP,
                                order.qty, order.legs[-1][0], require_edge=False)
                self.orders[key] = (j,receipt)
        return self.orders[key]

    def close(self, j, side, qty):
        k = j+1
        fills = []
        used = {}
        while k < len(self.times) and self.times[k]-self.times[j] < HORIZON:
            k += 1
        while k < len(self.times) and qty:
            if self.books[k] is None:
                k += 1
                continue
            def available(n):
                book = self.books[n][side]
                for p in set(used).difference(px for px,_ in book['bids']):
                    del used[p]
                return dict(book, bids=[(p,max(0,q-used.get(p,0))) for p,q in book['bids']])
            book = available(k)
            order = sweep(book,SIDES[side],0,False,0,qty,require_edge=False)
            if not order:
                k += 1
                continue
            after = self.confirm(k,side)
            if after is None:
                deadline = self.times[k]+INTENT_TTL_MS
                k += 1
                while k < len(self.times) and self.times[k] <= deadline:
                    k += 1
                continue
            executable = sweep(available(after),SIDES[side],0,False,0,order.qty,order.legs[-1][0],require_edge=False)
            if executable:
                fills.append((self.times[after],'SELL',executable.qty,executable.net,executable.fee))
                qty -= executable.qty
                for p,q,_,_ in executable.legs:
                    used[p] = used.get(p,0)+q
            k = after+1
        if qty and self.label:
            at,winner = self.label
            proceeds = qty//2 if winner=='Void' else qty*int(winner==SIDES[side])
            fills.append((at,'SETTLE',qty,proceeds,0))
        return fills

    def training(self):
        seen = set()
        out = []
        for (i,side),(x,friction,_) in self.inputs.items():
            bucket = (self.times[i]//15_000,side)
            if bucket in seen:
                continue
            seen.add(bucket)
            j, receipt = self.buy(i,side)
            if not receipt:
                continue
            fills = self.close(j,side,receipt.qty)
            if sum(f[2] for f in fills) < receipt.qty:
                continue
            y = (sum(f[3] for f in fills)-receipt.net)/receipt.qty
            out.append((fills[-1][0],x,(y+friction)/.1))
        return out

    def execute(self, beta, count):
        next_at = -1
        for i, now in enumerate(self.times):
            if now < next_at:
                continue
            signals = []
            for side in range(2):
                inp = self.inputs.get((i,side))
                if inp:
                    count['eligible_side_frames'] += 1
                    score = np.dot(beta,inp[0])*.1 - inp[1]
                    count['sum_roundtrip_cost_ppm'] += int(inp[1]*SCALE)
                    for floor, label in ((0, 'positive'), (.01, 'over_one_cent'), (.02, 'over_two_cents')):
                        if score > floor:
                            count[label] += 1
                    if score >= PREDICT_EDGE:
                        signals.append((score,side))
                        count['above_edge_side_frames'] += 1
            if not signals:
                continue
            score, side = max(signals)
            j, receipt = self.buy(i,side)
            count['intents'] += 1
            if j is None:
                count['no_independent_arrival'] += 1
                next_at = now + INTENT_TTL_MS + 1
                continue
            next_at = self.times[j]+1
            if not receipt:
                count['buy_limit_or_depth_failed'] += 1
                continue
            inp = self.inputs.get((j,side))
            if not inp or np.dot(beta,inp[0])*.1-inp[1] < PREDICT_EDGE:
                count['signal_failed_on_arrival'] += 1
                continue
            count['entered'] += 1
            closes = self.close(j,side,receipt.qty)
            count['fully_exited_early'] += int(sum(f[2] for f in closes if f[1]=='SELL')==receipt.qty)
            count['any_early_exit'] += int(any(f[1]=='SELL' for f in closes))
            return SIDES[side], [(self.times[j],'BUY',receipt.qty,-receipt.net,receipt.fee)]+closes
        return None, []


def model(training, time):
    xs,ys,weights = [],[],[]
    count = 0
    for history in training:
        rows = [(x,y) for released,x,y in history if released<time]
        if not rows:
            continue
        count += 1
        for x,y in rows:
            xs.append(x);ys.append(y);weights.append(1/len(rows))
    if count < MIN_TRAIN:
        return None,count,len(xs)
    x,y,w = np.array(xs),np.array(ys),np.array(weights)
    beta = np.linalg.solve(x.T@(w[:,None]*x)+np.diag(RIDGE),x.T@(w*y))
    return beta,count,len(xs)


def reconcile(trades, outcomes, end):
    cash=1000*SCALE;basis={};fees=pnl=peak=dd=hold=matched=0
    daily = defaultdict(Counter)
    for at,slug,side,action,q,net,fee in sorted(trades):
        if at >= end:
            continue
        assert q>0
        if action=='BUY':
            assert slug not in basis and cash >= ROUND_CAP and -net<=ROUND_CAP
            basis[slug]=(q,-net)
            if slug in outcomes and outcomes[slug][0]<end:
                w=outcomes[slug][1]
                hold+=(q//2 if w=='Void' else q*(w==side))+net
                matched+=1
        else:
            shares,cost=basis[slug]
            release=cost*q//shares
            pnl+=net-release
            key=stamp(int(slug.split('-')[-1])*1000)[:10]
            daily[key]['net']+=net-release
            if shares==q:del basis[slug]
            else:basis[slug]=(shares-q,cost-release)
        cash+=net;fees+=fee
        peak=max(peak,pnl);dd=max(dd,peak-pnl)
    assert cash+sum(b for q,b in basis.values())==1000*SCALE+pnl
    return dict(pnl=pnl/SCALE,fees=fees/SCALE,max_realized_drawdown=dd/SCALE,cash=cash/SCALE,
                open=len(basis),open_basis=sum(b for q,b in basis.values())/SCALE,
                same_entries_hold_net=hold/SCALE,same_entries_with_known_resolution=matched,
                daily_net={d:r['net']/SCALE for d,r in daily.items()})


def main(cache):
    with cache.open('rb') as handle:markets,labels,records=pickle.load(handle)
    assert all(r[0]<END for r in records)
    by_market=defaultdict(list)
    for r in records:by_market[r[1]].append(r)
    outcomes={slug:(at,winner) for at,_,slug,winner in labels}
    history=[];beta=block=None;fits=[];counts=defaultdict(Counter);events=defaultdict(list)
    for slug, market in sorted(markets.items(),key=lambda x:x[1]['start']):
        if not by_market[slug]:continue
        now=market['start']*1000
        part='development' if now<FREEZE else 'internal_forward'
        boundary=(now//21_600_000)*21_600_000 if now<FREEZE else FREEZE
        if block!=boundary:
            beta,n,rows=model(history,boundary)
            fits.append(dict(as_of=stamp(boundary),markets=n,labels=rows,
                             beta=None if beta is None else beta.tolist()))
            block=boundary
        round=Round(market,by_market[slug],outcomes.get(slug))
        if beta is not None:
            side,fills=round.execute(beta,counts[part])
            for at,act,q,net,fee in fills:
                events[part].append((at,slug,side,act,q,net,fee))
        if now<FREEZE:
            history.append(round.training())
    for count in counts.values():
        cost = count.pop('sum_roundtrip_cost_ppm',0)
        count['mean_quoted_roundtrip_cost_per_share'] = cost/(SCALE*count['eligible_side_frames']) if count['eligible_side_frames'] else None
    trades = [{'window':phase,'at':stamp(at),'slug':slug,'side':side,'action':action,'shares':q/SCALE,
               'cash_flow':net/SCALE,'fee':fee/SCALE} for phase,legs in events.items()
               for at,slug,side,action,q,net,fee in legs]
    return {'horizon_ms':HORIZON,'threshold':PREDICT_EDGE,'fits':fits,'trades':trades,
            'windows':{p:{'execution':counts[p],'account':reconcile(events[p],outcomes,end)}
                       for p,end in [('development',FREEZE),('internal_forward',END)]}}


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('dev_cache',type=Path)
    args=parser.parse_args()
    result=main(args.dev_cache)
    (HERE/'roundtrip-result.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result['windows'],indent=2))
