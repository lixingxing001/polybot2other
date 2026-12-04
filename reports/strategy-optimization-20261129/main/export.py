"""Read the receipt-v3 paper campaign in SQLite query-only mode."""
from datetime import datetime
import gzip
import json
from pathlib import Path
import sqlite3
import sys

CAMPAIGN='receipt-v3-2dba8f3'
ROOT=Path('/opt/edgepulse/main-r1/runs')/CAMPAIGN
CUT=datetime.fromisoformat('2026-11-29T00:45:00+08:00').timestamp()


def open_db(path):
    c=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
    c.row_factory=sqlite3.Row
    c.execute('pragma query_only=on')
    c.execute('begin')
    return c


portfolio=open_db(ROOT/'portfolio/paper.sqlite3')
decisions=[dict(r) for r in portfolio.execute('select round_id,started_at,decision_at,regime,candidate_key from main_r1_selector_decisions where decision_at<? order by decision_at',(CUT,))]
cohorts=[dict(available=r['available_at'],**json.loads(r['payload_json'])) for r in portfolio.execute(
    'select available_at,payload_json from main_r1_selector_cohorts where available_at<? order by available_at',(CUT,))]
arms={}
for arm in ('MAIN','MAIN_FLOOR_060','FAST','PLUS'):
    c=open_db(ROOT/'shadows'/arm/'paper.sqlite3')
    audit_rows={}
    for oid,txt in c.execute("select order_id,detail_json from main_r1_decisions where code in ('MATCHED','ZERO_FILL') and order_id is not null"):
        detail=json.loads(txt)
        if detail.get('book',{}).get('asks'):audit_rows[oid]=detail
    entries=[]
    for r in c.execute('''select o.id, o.round_id, o.side,o.status,o.created_at,o.updated_at,o.limit_price,o.requested_cash,o.cash_spent,
         o.fee,o.filled_shares,o.execution_mode,s.phase,s.payload,t.status trade_status,t.opened_at,t.settled_at,t.payout,
         t.pnl,t.settlement_source from paper_orders o left join paper_sim_orders s on s.order_id=o.id
         left join trades t on t.id=o.trade_id where o.created_at<? order by o.created_at,o.id''',(CUT,)):
        row=dict(r)
        sim=json.loads(row.pop('payload') or '{}')
        row['sim']={k:sim.get(k) for k in ('action','submitted_at','matched_at','confirmed_at','arrival_at','arrival_deadline',
            'amount','notional_budget','info','minimum_shares','limit','side','arrival_model','execution_basis')}
        evidence=audit_rows.get(row['id'],{})
        book=sim.get('arrival_book') or evidence.get('book') or {}
        row['consumed']=evidence.get('consumed_before') or {}
        row['audit_fill']=evidence.get('fill')
        row['arrival']={k:book.get(k) for k in ('source_ms','received_ms','best_ask','best_bid','asks')}
        row['fills']=[dict(z) for z in c.execute('select level_index,price,shares,notional,fee,cash_spent,created_at from paper_fills where order_id=? order by level_index',(row['id'],))]
        entries.append(row)
    arms[arm]=entries
    c.close()
out=dict(campaign=CAMPAIGN,cut=CUT,decisions=decisions,cohorts=cohorts,arms=arms)
sys.stdout.buffer.write(gzip.compress(json.dumps(out,separators=(',',':')).encode(),mtime=0))
