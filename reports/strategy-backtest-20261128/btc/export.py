"""Read-only projection. Run on the research-data host and redirect stdout locally.

python3 export.py frames|reference|labels|prices|kelly > /path/to/name.jsonl.gz
"""
import gzip
import json
from pathlib import Path
import sqlite3
import sys
from datetime import datetime

BASE = Path('/opt/edgepulse')
END = int(datetime.fromisoformat('2026-11-28T23:50:00+08:00').timestamp())

def reader(path):
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)
    db.execute('pragma query_only=on')
    db.row_factory = sqlite3.Row
    db.execute('begin')
    return db

def frames(emit, signal_inputs=False):
    if signal_inputs:
        campaign=json.loads((BASE/'kelly-r1/runs/20261126-v1/campaign.json').read_bytes())
        emit(['config',campaign['config']['base_main']])
    for p in sorted((BASE/'main-r1/runs').glob('*/shadows/MAIN/paper.sqlite3')):
        db = reader(p)
        market = {r['round_id']: r for r in db.execute('select * from market_rounds where started_at < ?', (END,))}
        emitted = set()
        for r in market.values():
            if signal_inputs: continue
            emit(['m', r['round_id'], r['started_at'],r['ends_at'],r['condition_id'],r['up_token'],r['down_token'],r['target_price'],r['outcome'],r['settled_at'],r['settlement_source']])
        for rid, encoded in db.execute('select round_id, detail_json from main_r1_decisions where observed_at < ? order by id',(END,)):
            if rid not in market: continue
            detail = json.loads(encoded)
            f = detail.get('frame') or {}
            at = f.get('observed_at')
            if not at or at >= END or f.get('error') or not market[rid]['started_at'] <= at < market[rid]['ends_at'] - 10: continue
            key = (rid, int(at//5))
            if key in emitted: continue
            quotes = f.get('quotes') or {}
            ref = f.get('reference') or {}
            price = f.get('price') or {}
            if not ref.get('protocol_verified') or not ref.get('ready') or price.get('target_price_fallback'): continue
            sides = []
            for side in ('Up','Down'):
                b = quotes.get(side) or {}
                ks = ('best_bid','bid_size','best_ask','ask_size','min_order_size','source_ms','received_ms','tick_size')
                if not all(b.get(k) for k in ks) or not all(0 <= at*1000-b[k] <= 3000 for k in ('source_ms','received_ms')):break
                if b.get('token_id') != market[rid][side.lower()+'_token'] or not 0 < b['best_bid'] <= b['best_ask'] < 1:break
                sides.append([b[k] for k in ks])
            twap=(ref.get('latest') or {}).get('price.crypto.twap') or {}
            if len(sides)!=2 or not twap.get('fresh') or not all(twap.get(k) for k in ('source_ms','received_ms','price')): continue
            if not all(0<=at*1000-twap[k]<=4000 for k in ('source_ms','received_ms')) or not price.get('target_price'):continue
            emitted.add(key)
            if signal_inputs:
                emit(['p',rid,at,price])
                continue
            emit(['q',rid,at,price['target_price'],twap['source_ms'],twap['received_ms'],twap['price'],sides])
        db.close()

def reference(emit):
    d = reader(BASE/'data/live-accounts/market.references.sqlite3')
    for x in d.execute('select round_id,checked_at,official_open from reference_validation where verified=1 and checked_at < ?',(END,)):
        emit(['v',*x])
    for x in d.execute("select source_ms,received_ms,price from reference_ticks where channel='price.crypto.twap' and source_ms < ? and received_ms < ? order by source_ms",(END*1000, END*1000)):
        emit(['t',*x])
    d.close()

def labels(emit):
    paths = [BASE/'data/polybot2other-real-btc.sqlite3']
    paths += list((BASE/'data/strategy-experiments').glob('*.sqlite3'))
    paths += list((BASE/'main-r1/runs').glob('*/shadows/*/paper.sqlite3'))
    paths += list((BASE/'main-r1/runs').glob('*/portfolio/paper.sqlite3'))
    paths += list((BASE/'kelly-r1/runs/20261126-v1').glob('*/paper.sqlite3'))
    first_receipts={}
    for p in paths:
        d=reader(p)
        fields={r[1] for r in d.execute('pragma table_info(market_rounds)')}
        if {'outcome','settled_at','settlement_source','condition_id','up_token','down_token'}<=fields:
            for r in d.execute("""select round_id,condition_id,up_token,down_token,outcome,settled_at
                 from market_rounds where symbol='BTC' and settlement_source='polymarket_official' and
                 outcome in ('Up','Down') and ends_at<=settled_at and settled_at<? and started_at>=?""",(END,END-7*86400)):
                rid,cond,up,down,winner,at=r
                key=(rid,cond,up,down)
                if key in first_receipts and first_receipts[key][0]!=winner:raise ValueError(rid)
                if key not in first_receipts or at<first_receipts[key][1]:
                    first_receipts[key]=(winner,at)
        d.close()
    for key,(winner,at) in first_receipts.items():
        emit([*key,winner,at])

def kelly(emit):
    k = reader(BASE/'kelly-r1/runs/20261126-v1/probabilities.sqlite3')
    for r in k.execute("""select round_id,signal_family,side,raw_score,time_left,decision_at,ends_at,quote_cost,
                   recorded_at,outcome,label_observed_at,label_source,prediction_json
                   from kelly_probability_observations where recorded_at < ? order by decision_at""",(END,)):
        emit(['k',dict(r)])
    k.close()
    o = reader(BASE/'kelly-signal-observer/runs/20261126-v1/observer.sqlite3')
    for r in o.execute("""select round_id,decision_at,side,state,cost,fees,payout,quantity,settled,outcome,submitted from observations where decision_at<? order by decision_at""",(END,)):
        emit(['o',dict(r)])
    o.close()

if __name__=='__main__':
    with gzip.GzipFile(fileobj=sys.stdout.buffer,mode='wb',compresslevel=2,mtime=0) as stream:
        def write(row):
            stream.write((json.dumps(row,separators=(',',':'))+'\n').encode())
        {'labels':labels,'frames':frames,'prices':lambda emit:frames(emit,True),'reference':reference,'kelly':kelly}[sys.argv[1]](write)
