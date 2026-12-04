"""Replay the R1 selector and its unchanged four training wallets before sizing portfolio entries."""
from collections import Counter
import gzip
import heapq
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import patch

from archive import Archive, HERE
from polybot2other.config import Settings
from polybot2other.main_r1_cohort import CohortCollector
from polybot2other.main_r1_execution import MainR1Execution, OBSERVED_MODEL
from polybot2other.main_r1_paper import CANDIDATES, common_inputs_ready, fixed_plan
from polybot2other.main_r1_selector import MainR1Selector
from polybot2other.optimized_fast import FastDecisionJournal
from polybot2other.optimized_plus import PlusDecisionJournal
from polybot2other.paper_execution import ExecutionPolicy
from polybot2other.storage import TradeStore

BASE = dict(min_confidence=.62, min_edge=.02, min_price_distance_bps=3.5, max_entry_price=.72,
            max_spread=.08, min_ask_size=1., min_time_left_seconds=20, max_time_left_seconds=285,
            max_quote_age_ms=3000)


class ReplayShadow(MainR1Execution):
    def _frame(self, raw, info=None):
        # All frames already have sealed, unique observation IDs and token/matching rules.
        # Single-threaded replay never modifies or recycles a frame's prices or levels.
        return raw

    def _audit(self, frame, code, *, order_id=None, **details):
        self.audit_counts[code]+=1
        if order_id is not None:
            super()._audit(frame,code,order_id=order_id,**details)


def run():
    src = Archive()
    start = src.now
    clock = lambda: src.now
    capture = lambda: src.current
    feed = SimpleNamespace(references=src, capture=capture)
    store = TradeStore(Path(':memory:'), 1000)
    selector = MainR1Selector(store, history_reader=src.selector_history, clock=clock)
    engines = {}
    for name in CANDIDATES:
        key=f'MAIN_R1_SHADOW_{name}_PAPER_V1'
        s=TradeStore(Path(':memory:'), 1000)
        wallet=SimpleNamespace(store=s,_lock=threading.RLock(),paper_trading_paused=False,_sync_shared_market_inputs=capture)
        config=dict(revision=1, mode='PAPER_ONLY',live_enabled=False,base_main=BASE,
                    execution_model={'arrival_model':OBSERVED_MODEL},
                    strategies={key:dict(enabled=True,stake_dollars=5,max_open_trades=2,max_daily_loss=0)})
        settings=Settings(**BASE,initial_balance=1000,stake_dollars=5,tick_seconds=2,max_open_trades=2,
                          max_daily_loss=0,managed_live_enabled=False,live_trading_runtime_enabled=False,
                          market_scout_enabled=False)
        engine=ReplayShadow(wallet,key,settings,frame_reader=capture,info_reader=lambda m,force=False:src.meta(src.current),
                            book_reader=lambda token: next((q for q in src.current.quotes.values() if q['token_id']==token),{}),
                            config_reader=lambda v=config:v,feed=feed,policy=ExecutionPolicy(),clock=clock,
                            entry_plan_reader=lambda f,n=name:fixed_plan(n,f))
        engine.audit_counts=Counter()
        s.conn.executescript("""create index replay_phases on paper_sim_orders(phase);
            create index replay_releases on paper_sim_claims(released_at,available_at);
            create index replay_outcomes on trades(status,settled_at);
            create index replay_round_orders on paper_orders(round_id);""")
        engines[name]=engine
    cohorts=CohortCollector(store,engines,selector,clock=clock,start_at=start,min_time_left_seconds=20,
                            max_time_left_seconds=285,tick_seconds=2)
    labels=sorted((m.receipt,r,m.winner) for r,m in src.markets.items())

    def resolve(until):
        while labels and labels[0][0]<=until:
            src.now,rid,winner=heapq.heappop(labels)
            cohorts.record_resolution(rid,dict(market_slug=rid,price_source='Gamma:outcomePrices',outcome=winner))
            for engine in engines.values():
                engine.store.settle_round_outcome(rid,winner,src.now,settlement_source='polymarket_official')
            cohorts.flush_completed()

    with patch('time.time',clock), patch.object(FastDecisionJournal,'record',lambda *args,**kwargs:None), \
         patch.object(PlusDecisionJournal,'record',lambda *args,**kwargs:None):
        last_rid=None
        for n,frame in enumerate(src.stream(),1):
            t=frame.observed_at
            resolve(t)
            src.now=t
            market=frame.market
            if market.round_id!=last_rid:
                for engine in engines.values():
                    engine.store.upsert_round(market)
                last_rid=market.round_id
            # Real-time order polling is independent of decision evaluation.
            for engine in engines.values():
                engine.poll()
            if n%21600==0:
                print(n,[e.store.conn.execute('select count(*) from trades').fetchone()[0] for e in engines.values()],
                      store.conn.execute('select count(*) from main_r1_selector_cohorts').fetchone()[0],flush=True)
            if (t-start)%2 or t<market.ends_at-285 or not common_inputs_ready(frame,t):
                continue
            decision=selector.choose_for_entry(frame,market.ends_at-20)
            if decision.get('locked') is False:
                continue
            success={}
            for name,engine in engines.items():
                returned=engine.decide()
                success[name]=bool(engine.last_observation_valid and returned.market==market and not returned.error)
            cohorts.observe_cycle(frame,success)
            cohorts.flush_completed()
        resolve(float('inf'))
        src.now=max(src.now,src.current.observed_at)+65
        for engine in engines.values():
            engine.poll()
        cohorts.flush_completed()
    db=store.conn
    choices=[dict(r) for r in db.execute('select round_id,decision_at,regime,candidate_key,payload_json from main_r1_selector_decisions order by decision_at')]
    stats=dict(shadow_orders={name:dict(engine.store.conn.execute('select status,count(*) from paper_orders group by status')) for name,engine in engines.items()},
               coverage=dict(db.execute('select status,count(*) from main_r1_cohort_coverage group by status')),
               selected=dict(Counter(v['candidate_key'] or 'WAIT' for v in choices)),
               learned=db.execute('select count(*) from main_r1_selector_cohorts').fetchone()[0],
               calendar=len(src.markets))
    print(stats,flush=True)
    with gzip.open(HERE/'r1-choices.json.gz','wt') as out:
        json.dump(dict(choices=choices,stats=stats),out,separators=(',',':'))
    if not any(v['candidate_key'] for v in choices):
        (HERE/'r1.json').write_text(json.dumps(dict(key='MAIN_R1_ADAPTIVE_PAPER_V1',name='MAIN-R1 · 自适应组合',
                    trades=[],cash=1000.,realized=0.,**stats),ensure_ascii=False,indent=2)+'\n')


if __name__=='__main__':
    run()
