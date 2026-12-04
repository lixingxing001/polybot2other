"""A causal two-book IOC replay of the pre-registered opening contrarian rules."""
import argparse
from collections import Counter,defaultdict
from dataclasses import dataclass,field
from datetime import datetime
import hashlib,json,pickle
from pathlib import Path

from polybot2other.twap_ledger import CONFIRM_MS,INTENT_TTL_MS,MODEL_AGE_MS,ROUND_CAP,SCALE,SIDES,refreshed_book,sweep
from replay_twap import BEIJING,book_from_row

HERE=Path(__file__).resolve().parent


@dataclass
class Round:
    sides:list=field(default_factory=lambda:[{},{}])
    pending:dict|None=None
    bought:int|None=None
    qty:int=0
    basis:int=0


class Account:
    def __init__(self,variant,stress):
        self.variant=variant
        self.stress=stress
        self.rounds=defaultdict(Round)
        self.cash=1000*SCALE
        self.tally=Counter()
        self.daily=defaultdict(Counter)
        self.fills=[]
        self.pnl=self.peak=self.drawdown=self.fees=0

    def record(self,slug,at,action,side,q,flow,fee,pnl,signal=None,source=None):
        self.cash+=flow
        self.pnl+=pnl or 0
        self.fees+=fee
        self.peak=max(self.peak,self.pnl)
        self.drawdown=max(self.drawdown,self.peak-self.pnl)
        day=datetime.fromtimestamp(int(slug.split('-')[-1]),BEIJING).date().isoformat()
        for dest in (self.daily[day],self.tally):
            dest[action]+=1
            dest['realized']+=pnl or 0
            dest['fees']+=fee
            if pnl is not None:
                dest['positive_legs']+=pnl>0
        self.fills.append(dict(slug=slug,at=at,action=action,side=SIDES[side],shares=q/SCALE,
                               cash_flow=flow/SCALE,fee=fee/SCALE,pnl=None if pnl is None else pnl/SCALE,
                               signal_ms=signal,source_ms=source))

    def settle(self,slug,at,winner):
        r=self.rounds.get(slug)
        if not r or not r.qty:return
        gross=r.qty//2 if winner=='Void' else r.qty*int(winner==SIDES[r.bought])
        self.record(slug,at,'SETTLE',r.bought,r.qty,gross,0,gross-r.basis)
        r.qty=r.basis=0
        r.pending=None

    def signal(self,p,books):
        signals=[]
        for side,b in enumerate(books):
            if b['asks'][0][0]>=SCALE//2:
                continue
            fair=round((p if side==0 else 1-p)*SCALE)
            order=sweep(b,SIDES[side],fair,True,ROUND_CAP)
            if order:
                signals.append((order.edge,1-side))
        return max(signals)[1] if signals else None

    def observe(self,slug,market,at,p,model_stamp,raw):
        r=self.rounds[slug]
        if r.bought is not None and (self.variant!='C' or r.qty==0):
            return
        try:
            states=[refreshed_book(book_from_row(b),r.sides[i],at) for i,b in enumerate(raw)]
        except (ValueError,TypeError,ArithmeticError):
            r.pending=None
            return
        books=[b for b,_ in states]
        r.sides=[s for _,s in states]
        if p is None or not market['start']*1000<=model_stamp<=at or at-model_stamp>MODEL_AGE_MS:
            r.pending=None
            return
        want=self.signal(p,books)
        buy=r.bought is None
        if want is None or (not buy and want==r.bought):
            r.pending=None
            return
        side=want if buy else r.bought
        up_mid=sum((books[0]['bids'][0][0],books[0]['asks'][0][0]))/(2*SCALE)
        down_mid=sum((books[1]['bids'][0][0],books[1]['asks'][0][0]))/(2*SCALE)
        up_q=(up_mid+1-down_mid)/2
        if self.variant=='B' and (up_q if side==0 else 1-up_q)<.55-1e-12:
            r.pending=None
            return
        b=books[side]
        orig=sweep(b,SIDES[side],0,buy,min(self.cash,ROUND_CAP),None if buy else r.qty,require_edge=False)
        if not orig:
            r.pending=None
            return
        action='BUY' if buy else 'SELL'
        if (not r.pending or r.pending['action']!=action or r.pending['side']!=side
                or at-r.pending['at']>INTENT_TTL_MS):
            self.tally[action+'_INTENTS']+=1
            r.pending=dict(at=at,source=b['source'],side=side,qty=orig.qty,limit=orig.legs[-1][0],action=action)
            return
        pend=r.pending
        extra=5000 if self.stress else 0
        if (b['source']<=max(pend['source'],pend['at']+extra)
                or b['received']<pend['at']+CONFIRM_MS+extra):
            return
        r.pending=None
        if self.stress:
            k='asks' if buy else 'bids'
            adjust=b['tick'] if buy else -b['tick']
            b=dict(b)
            b[k]=[(price+adjust,shown) for price,shown in b[k] if 0<price+adjust<SCALE]
        order=sweep(b,SIDES[side],0,buy,min(self.cash,ROUND_CAP),pend['qty'],pend['limit'],require_edge=False)
        if not order:
            self.tally[action+'_LIMIT_OR_MIN_FAILED']+=1
            return
        if buy:
            r.bought=side
            r.qty=order.qty
            r.basis=order.net
            self.record(slug,at,'BUY',side,order.qty,-order.net,order.fee,None,pend['at'],b['source'])
        else:
            cost=r.basis*order.qty//r.qty
            r.qty-=order.qty
            r.basis-=cost
            self.record(slug,at,'SELL',side,order.qty,order.net,order.fee,order.net-cost,pend['at'],b['source'])
            for price,qty,_,_ in order.legs:
                key=str(price + (b['tick'] if self.stress else 0))
                used=r.sides[side]['used']
                used[key]=used.get(key,0)+qty

    def summary(self):
        def view(counter):
            return {k:v/SCALE if k in ('realized','fees') else v for k,v in counter.items()}
        total_basis=sum(r.basis for r in self.rounds.values())
        assert self.cash+total_basis-1000*SCALE==self.pnl and min(r.qty for r in self.rounds.values())>=0
        return {**view(self.tally),'ending_cash':self.cash/SCALE,'open':sum(r.qty>0 for r in self.rounds.values()),
                'open_cost':total_basis/SCALE,'max_realized_drawdown':self.drawdown/SCALE,
                'daily':{d:view(v) for d,v in self.daily.items()}}


def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('window',choices=['dev','test'])
    parser.add_argument('cache',type=Path)
    args=parser.parse_args()
    source_hash={p.name:digest(p) for p in [HERE/'protocol.md',HERE/'prepare.py',Path(__file__)]}
    lockfile=HERE/'lock.json'
    if args.window=='dev':
        variants='ABC'
    else:
        lock=json.loads(lockfile.read_text())
        if lock['hashes']!=source_hash:raise SystemExit('Source differs from frozen version')
        variants=lock['selected']
        if not variants:raise SystemExit('No eligible dev result')
    with args.cache.open('rb') as f:markets,records=pickle.load(f)
    arms={v+suffix:Account(v,bool(suffix)) for v in variants for suffix in ('','_stress')}
    for at,kind,slug,row in records:
        for account in arms.values():
            if kind:
                account.settle(slug,at,row)
            else:
                p,stamp,raw=row
                account.observe(slug,markets[slug],at,p,stamp,raw)
    scores={key:account.summary() for key,account in arms.items()}
    result={'window':args.window,'markets':len(markets),'decision_frames':sum(not x[1] for x in records),'scores':scores}
    if args.window=='dev':
        selected=[v for v in variants if scores[v].get('realized',0)>0]
        lockfile.write_text(json.dumps({'selected':selected,'hashes':source_hash},indent=2)+'\n')
    else:
        result['lock_sha256']=digest(lockfile)
    (HERE/(args.window+'.json')).write_text(json.dumps(result,indent=2)+'\n')
    with (HERE/(args.window+'-fills.jsonl')).open('w') as f:
        for arm,account in arms.items():
            for fill in account.fills:
                f.write(json.dumps({'arm':arm,**fill})+'\n')
    print([(key,v.get('BUY',0),v.get('SELL',0),v.get('realized',0),v['max_realized_drawdown'])
           for key,v in scores.items()])

if __name__=='__main__':main()
