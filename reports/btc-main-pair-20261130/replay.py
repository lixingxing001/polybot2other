"""Replay the deployed BTC Paper adapters and their original SQLite execution/settlement engine."""
import argparse
from collections import Counter
import gzip
import heapq
import json
import math
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import patch

from polybot2other.config import Settings
from polybot2other.paper_execution import ExecutionPolicy,PaperExecution
from polybot2other.storage import TradeStore
from inputs import HERE,October,November


class RecordedExecution(PaperExecution):
    def event(self,code,message):
        self.blocks[code]+=1
        if code=='EXECUTION_WAIT' and '模拟执行读取失败' in message:
            raise RuntimeError(message)
        super().event(code,message)


class Replay:
    def __init__(self,source,name,stake,loss,delay,*,initial_balance=100.):
        if not math.isfinite(initial_balance) or initial_balance <= 0:
            raise ValueError("initial_balance must be positive and finite")
        self.source=source
        self.now=min(x.start for x in source.markets.values())
        self.current=None
        self.store=TradeStore(Path(':memory:'),initial_balance)
        rule=dict(stake_dollars=stake,max_open_trades=2,max_daily_loss=loss)
        self.rule=rule
        settings=Settings(initial_balance=initial_balance,min_price_distance_bps=3.5,market_scout_enabled=False,live_trading_runtime_enabled=False)
        config=dict(revision=1,strategies={name:rule})
        bot=SimpleNamespace(store=self.store,_lock=threading.RLock(),paper_trading_paused=False,
                            _sync_shared_market_inputs=lambda:self.current)
        def info(m,force=False):
            meta=source.markets[m.round_id]
            book=self.current.quotes.get(self.side) or next(iter(self.current.quotes.values()),{})
            return dict(fee_rate=meta.rate,fee_exponent=meta.exponent,tick_size=book.get('tick_size','0.01'))
        def book(token):
            self.side='Up' if token==self.current.market.up_token else 'Down'
            return self.current.quotes.get(self.side,{})
        self.side='Up'
        self.engine=RecordedExecution(bot,name,settings,frame_reader=lambda:self.current,
                                     info_reader=info,book_reader=book,config_reader=lambda:config,
                                     feed=SimpleNamespace(references=self),policy=ExecutionPolicy(arrival_floor_seconds=delay),
                                     clock=lambda:self.now)
        self.engine.blocks=Counter()
        # These two strategies use only cash_balance from this view. Read the same authoritative balance
        # directly, avoiding a full Python scan of every historical position on every eligible tick.
        self.engine.signals.views[name].account=self.store.account
        self.store.conn.executescript("""create index if not exists replay_phases on paper_sim_orders(phase);
            create index if not exists replay_claims on paper_sim_claims(released_at,available_at);
            create index if not exists replay_trade_settles on trades(status,settled_at);
            create index if not exists replay_trade_round on trades(round_id);""")
        self.labels=sorted((m.receipt,slug,m.winner) for slug,m in source.markets.items())
        heapq.heapify(self.labels)
        self.deferred={}
        self.last_decision=float('-inf')
        self.frames=self.usable=0
        self.pairs=set()
        self.one_sided=set()
        self.candles=set()

    def points(self,*args):
        return self.source.history.points(*args)

    def settle(self,slug,winner):
        if self.engine.settlement_blocked(slug):
            self.deferred[slug]=winner
            return
        self.store.settle_round_outcome(slug,winner,now=self.now,settlement_source='polymarket_official')
        self.deferred.pop(slug,None)

    def labels_through(self,t):
        while self.labels and self.labels[0][0]<=t:
            self.now,slug,winner=heapq.heappop(self.labels)
            self.settle(slug,winner)

    def run(self,max_frames=None):
        with patch('time.time',lambda:self.now):
            for f in self.source.stream():
                t=f.observed_at
                assert t>=self.now
                self.labels_through(t)
                self.now=t
                self.current=f
                self.engine.poll()
                for slug,winner in list(self.deferred.items()):
                    self.settle(slug,winner)
                self.frames+=1
                self.candles.add(f.market.round_id)
                if not f.error:
                    self.usable+=1
                    good=f.valid_quotes(t)
                    if good:
                        self.one_sided.add(f.market.round_id)
                    if len(good)==2:
                        self.pairs.add(f.market.round_id)
                if t-self.last_decision>=2-1e-8:
                    self.last_decision=t
                    self.engine.decide()
                if max_frames and self.frames>=max_frames:
                    break
            self.labels_through(float('inf'))
            self.now=max(self.now,self.current.observed_at)+65
            self.engine.poll()
        return self.output()

    def output(self):
        conn=self.store.conn
        orders=Counter(dict(conn.execute('select status,count(*) from paper_orders group by status')))
        trades=[]
        for r in conn.execute("""select t.id,t.round_id,t.side,t.opened_at,t.settled_at,t.stake,t.shares,t.payout,t.pnl,
                t.status,t.entry_price,t.confidence,o.fee,o.requested_cash,s.payload from trades t join paper_orders o on
                o.trade_id=t.id join paper_sim_orders s on s.order_id=o.id order by t.opened_at,t.id"""):
            trade=dict(r)
            order=json.loads(trade.pop('payload'))
            b=order['arrival_book']
            assert trade['round_id']==order['round_id'] and order['matched_at']>=order['submitted_at']+self.engine.policy.arrival_floor_seconds-1e-6
            assert min(b['received_ms'],b['source_ms'])>=1000*order['submitted_at']
            assert order['confirmed_at']+1e-6>=order['submitted_at']+self.engine.policy.confirmation_seconds
            assert 0<trade['stake']<=trade['requested_cash']+.000001
            assert all(z['price']<=order['limit']+1e-7 for z in order['fill']['levels'])
            assert abs(sum(z['cash_spent'] for z in order['fill']['levels'])-trade['stake'])<.00002
            meta=self.source.markets[trade['round_id']]
            if trade['status']=='SETTLED':
                assert trade['settled_at']>=meta.receipt and abs(trade['payout']-(trade['shares'] if trade['side']==meta.winner else 0))<1e-6
                assert abs(trade['pnl']-(trade['payout']-trade['stake']))<.000002
            trade.update(submitted=order['submitted_at'],arrival=order['matched_at'],confirm=order['confirmed_at'],
                         limit=order['limit'],winner=meta.winner,fee_rate=meta.rate)
            trades.append(trade)
        account=self.store.account()
        pending=self.engine.pending()
        unclaimed=self.engine.pending_cash()
        assets=account['cash_balance']+sum(t['stake'] for t in trades if t['status']=='OPEN')+unclaimed+sum(o['amount'] for o in pending)
        assert abs(assets-account['initial_balance']-sum(t['pnl'] or 0 for t in trades))<.0002
        assert sum(t['status']=='SETTLED' for t in trades)==len(trades) and not pending and unclaimed==0, (pending,unclaimed)
        return dict(frames=self.frames,reference_ready=self.usable,calendar_markets=len(self.source.markets),
                    observed_markets=len(self.candles),ready_with_one_side=len(self.one_sided),
                    ready_with_both_sides=len(self.pairs),events=self.engine.blocks,orders=orders,
                    initial_balance=account['initial_balance'],strategy=self.engine.strategy_id,rule=self.rule,
                    cash=account['cash_balance'],realized=account['realized_pnl'],trades=trades)


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('period',choices=['oct','nov'])
    p.add_argument('scenario',choices=['main20','main10','opt10','opt20'])
    p.add_argument('--initial-balance',type=float,default=100.)
    p.add_argument('--daily-loss-limit',type=float)
    p.add_argument('--delay',type=int,default=1)
    p.add_argument('--limit',type=int)
    args=p.parse_args()
    source=October() if args.period=='oct' else November()
    name,stake,loss={'main20':('MAIN',20,300),'main10':('MAIN',10,100),'opt10':('MAIN_OPTIMIZED',10,100),'opt20':('MAIN_OPTIMIZED',20,100)}[args.scenario]
    tag=args.scenario
    if args.daily_loss_limit is not None and args.daily_loss_limit!=loss:
        if not math.isfinite(args.daily_loss_limit) or args.daily_loss_limit<=0:
            p.error('daily loss limit must be positive and finite')
        loss=args.daily_loss_limit
        tag+=f'-loss{loss:g}'
    run=Replay(source,name,stake,loss,args.delay,initial_balance=args.initial_balance)
    out=run.run(args.limit)
    if not args.limit:
        folder=HERE if args.initial_balance==100 else HERE/f'capital-{args.initial_balance:g}'
        folder.mkdir(exist_ok=True)
        dest=folder/f'{args.period}-{tag}-{args.delay}s.json.gz'
        with gzip.GzipFile(str(dest),'wb',mtime=0) as f:
            f.write(json.dumps(out,sort_keys=True,separators=(',',':')).encode())
    print(args.period,name,stake,args.delay,out['frames'],out['orders'],len(out['trades']),round(out['realized'],4),flush=True)
