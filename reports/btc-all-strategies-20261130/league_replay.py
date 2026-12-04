"""Replay the 24 deployed candidate policies and their control, using funded simulation wallets."""
from collections import Counter
import gzip
import heapq
import json
from unittest.mock import patch

from archive import Archive, HERE
from polybot2other import strategy_league as league
from polybot2other.forecast_paper import ForecastPaperPolicy
from polybot2other.strategy_league_policies import POLICIES


class FundedLeague(league.LeagueEngine):
    def _submit(self, key, signal, frame, now, book, info, position):
        if signal.action == 'BUY':
            cash, reserved = self.db.execute("""select cash,
                (select count(*) from league_orders where strategy_id=? and action='BUY' and status='PENDING')
                from league_accounts where strategy_id=?""", (key, key)).fetchone()
            if cash < (reserved+1)*league.BUDGET-1e-6:
                self.cash_blocks[key] += 1
                return '可用资金不足'
        return super()._submit(key, signal, frame, now, book, info, position)


def run():
    src = Archive()
    engine = FundedLeague(':memory:', start_at=src.now, clock=lambda: src.now)
    engine.cash_blocks = Counter()
    engine.db.execute('update league_accounts set cash=1000,equity=1000,equity_peak=1000')
    engine.db.execute('create index replay_pending on league_orders(strategy_id,status) where status=\'PENDING\'')
    engine.db.execute('create index replay_positions_round on league_positions(round_id)')
    engine.db.commit()
    model = ForecastPaperPolicy(src)
    labels = sorted((m.receipt, r, m.winner) for r,m in src.markets.items())
    def resolve(limit):
        while labels and labels[0][0] <= limit:
            at, rid, winner = heapq.heappop(labels)
            engine.settle(rid, winner, at, source='polymarket_official')
    assert league.catalog_hash() == json.loads((HERE/'roster.json').read_text())['catalog_hash']
    with patch.object(league,'BUDGET',20.), patch('polybot2other.forecast_paper._ObservedReferences', lambda cache, at: cache):
        for n, frame in enumerate(src.stream(), 1):
            now=frame.observed_at
            resolve(now)
            info=src.meta(frame)
            rules={s: {k:q[k] for k in ('token_id','tick_size','min_order_size')} for s,q in frame.quotes.items()}
            decision=model.evaluate(frame,info) if not frame.error and len(frame.valid_quotes(now))==2 else None
            engine.step(frame,decision,info,rules)
            if n % 21600==0:
                print(n,engine.db.execute('select count(*) from league_positions').fetchone()[0],flush=True)
        resolve(float('inf'))
    db=engine.db
    assert db.execute("select count(*) from league_orders where status='PENDING'").fetchone()[0]==0
    results={}
    for policy in POLICIES:
        k=policy.key
        wallet=dict(db.execute('select cash,realized from league_accounts where strategy_id=?',(k,)).fetchone())
        positions=[dict(r) for r in db.execute('select round_id,side,opened_at,closed_at,cost,bought_shares,proceeds,pnl,fees from league_positions where strategy_id=? order by opened_at',(k,))]
        events=[list(r) for r in db.execute('select at,round_id,pnl from league_pnl_events where strategy_id=? order by at,rowid',(k,))]
        orders=[dict(r) for r in db.execute("""select round_id,side,action,submitted_at,matched_at,status,limit_price,
            fee_rate,fee_exponent,cash,fee,filled_shares,arrival_source_ms,arrival_received_ms,fills
            from league_orders where strategy_id=? and status in ('FILLED','PARTIAL') order by matched_at,id""",(k,))]
        assert len(positions)==sum(o['action']=='BUY' for o in orders)
        assert all(p['closed_at'] is not None and p['cost']<=20.000001 for p in positions)
        for o in orders:
            assert o['matched_at']>=o['submitted_at']+1 and min(o['arrival_source_ms'],o['arrival_received_ms'])>=o['submitted_at']*1000
            o['fills']=json.loads(o['fills'])
        assert abs(wallet['cash']-1000-sum(p['pnl'] for p in positions))<.00015
        results[k]=dict(key=k,name=policy.name,positions=positions,events=events,orders=orders,
                        cash_blocks=engine.cash_blocks[k],**wallet)
    with gzip.open(HERE/'league.json.gz','wt') as out:
        json.dump(results,out,separators=(',',':'))
    print('verified',len(results),sum(len(v['positions']) for v in results.values()),flush=True)
    engine.close()

if __name__=='__main__':
    run()
