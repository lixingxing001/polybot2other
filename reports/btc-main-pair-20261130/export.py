"""Run read-only on the paper host. All output fields are public market data or simulated fills."""
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path('/opt/edgepulse')
START = datetime(2026, 11, 25, tzinfo=timezone.utc).timestamp()
END = datetime(2026, 11, 30, tzinfo=timezone.utc).timestamp()
CUT = END + 13 * 3600 + 45 * 60  # Beijing 21:45
PRIMARY = {'MAIN': ROOT/'data/polybot2other-real-btc.sqlite3',
           'MAIN_OPTIMIZED': ROOT/'data/strategy-experiments/main_optimized.sqlite3'}
CAMPAIGNS = sorted((ROOT/'main-r1/runs').glob('*/shadows/MAIN/paper.sqlite3'))


def connect(p):
    c = sqlite3.connect(p.as_uri()+'?mode=ro', uri=True)
    c.execute('pragma query_only=on')
    c.execute('begin')
    return c


def frames(emit):
    for p in CAMPAIGNS:
        c = connect(p)
        last = c.execute('select observed_at from main_r1_decisions order by id desc limit 1').fetchone()
        if not last or last[0] < START:
            c.close()
            continue
        markets = {}
        for slug,start,end,cond,up,down in c.execute(
                'select round_id,started_at,ends_at,condition_id,up_token,down_token from market_rounds where started_at>=? and started_at<?',
                (START, END)):
            markets[slug] = (up,down)
            emit(['m',slug,start,end,cond,up,down])
        seen = set()
        for slug,txt in c.execute('select round_id,detail_json from main_r1_decisions where observed_at>=? and observed_at<? order by id',(START,END+1)):
            if slug not in markets:
                continue
            f = json.loads(txt).get('frame') or {}
            t = f.get('observed_at')
            if not t or (slug,t) in seen or not START<=t<END:
                continue
            seen.add((slug,t))
            r=f.get('reference') or {}
            price=f.get('price') or {}
            quotes=[]
            for name,token in zip(('Up','Down'),markets[slug]):
                b=(f.get('quotes') or {}).get(name) or {}
                quotes.append([b.get(k) for k in ('best_bid','bid_size','best_ask','ask_size','min_order_size','source_ms','received_ms','tick_size')] if b.get('token_id')==token else None)
            refs=[]
            for channel in ('price.crypto','price.crypto.twap'):
                tick=(r.get('latest') or {}).get(channel) or {}
                refs.append([tick.get(k) for k in ('price','source_ms','received_ms','fresh')])
            emit(['f',slug,t,price.get('target_price'),bool(r.get('ready') and r.get('protocol_verified') and not f.get('error') and not price.get('target_price_fallback')),refs,quotes])
        c.close()


def references(emit):
    c=connect(ROOT/'data/live-accounts/market.references.sqlite3')
    for row in c.execute("select source_ms,received_ms,price from reference_ticks where channel='price.crypto' and source_ms>=? and source_ms<? order by source_ms",((START-180)*1000,END*1000)):
        emit(row)
    c.close()


def labels(emit):
    paths=list(PRIMARY.values())+CAMPAIGNS+list((ROOT/'main-r1/runs').glob('*/portfolio/paper.sqlite3'))+list((ROOT/'data/strategy-experiments').glob('*.sqlite3'))
    result={}
    for p in dict.fromkeys(paths):
        c=connect(p)
        if c.execute("select 1 from sqlite_master where name='market_rounds'").fetchone():
            for slug,cond,up,down,winner,t in c.execute("""select round_id,condition_id,up_token,down_token,outcome,settled_at from market_rounds where symbol='BTC' and settlement_source='polymarket_official' and outcome in ('Up','Down') and settled_at>=ends_at and started_at>=? and started_at<? and settled_at<=?""",(START,END,CUT)):
                key=slug,cond,up,down
                prior=result.get(key)
                if prior and prior[0]!=winner:
                    raise ValueError(slug)
                if prior is None or t<prior[1]:
                    result[key]=(winner,t)
        c.close()
    for k,v in sorted(result.items()):
        emit([*k,*v])


def ledger(emit):
    for name,p in PRIMARY.items():
        c=connect(p)
        for row in c.execute("""select t.id,t.round_id,t.side,t.opened_at,t.settled_at,t.status,t.stake,t.shares,t.payout,t.pnl,t.settlement_source,o.fee,o.requested_cash from trades t left join paper_orders o on o.trade_id=t.id and o.order_type='FAK' where t.opened_at<=? order by t.opened_at,t.id""",(CUT,)):
            emit([name,*row])
        c.close()


if __name__=='__main__':
    with gzip.GzipFile(fileobj=sys.stdout.buffer,mode='wb',compresslevel=1,mtime=0) as out:
        def write(row):
            out.write((json.dumps(row,separators=(',',':'))+'\n').encode())
        {'frames':frames,'references':references,'labels':labels,'ledger':ledger}[sys.argv[1]](write)
