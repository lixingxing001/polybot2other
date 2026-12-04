"""Read-only research-host projection, execution via SSH stdin, prints gzipped JSONL."""
import csv
from datetime import datetime
import gzip
import json
from pathlib import Path
import sqlite3
import sys
import time

BASE = Path('/opt/edgepulse')
START=int(datetime.fromisoformat('2026-11-28T23:50:00+08:00').timestamp())
END=int(datetime.fromisoformat('2026-11-29T02:50:00+08:00').timestamp())
OBSERVED=time.time()
def ro(path):
    db=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=2)
    db.execute('pragma query_only=on'); db.execute('begin'); db.row_factory=sqlite3.Row
    return db

# Reference needed by the legacy executable-frame exporter to check opening price and past returns.
with gzip.GzipFile(fileobj=sys.stdout.buffer,mode='wb',mtime=0) as out:
    def emit(kind,*row):
        out.write((json.dumps([kind,*row],separators=(',',':'))+'\n').encode())
    emit('window',START,END,OBSERVED)
    d=ro(BASE/'data/live-accounts/market.references.sqlite3')
    for x in d.execute('select round_id,checked_at,official_open from reference_validation where verified=1 and checked_at between ? and ?',
                       (START-50*3600,END)):
        emit('v',*x)
    for channel,earliest in [('price.crypto',START-32*60),('price.crypto.twap',START-50*3600)]:
        for x in d.execute('select source_ms,received_ms,price,snapshot from reference_ticks where channel=? and source_ms between ? and ? and received_ms<=? order by source_ms',
                           (channel,earliest*1000,END*1000,END*1000)):
            emit('s' if channel=='price.crypto' else 't',*x)
    d.close()
    paths=sorted((BASE/'main-r1/runs').glob('*/shadows/MAIN/paper.sqlite3'))
    for p in paths:
        d=ro(p)
        markets={r['round_id']:r for r in d.execute('select * from market_rounds where started_at >= ? and ends_at <= ? and symbol=?',(START,END,'BTC'))}
        for rid,m in markets.items():
            emit('m',rid,m['started_at'],m['ends_at'],m['condition_id'],m['up_token'],m['down_token'],
                 m['target_price'],m['outcome'],m['settled_at'],m['settlement_source'])
            seen=set()
            for rr in d.execute('select detail_json from main_r1_decisions where round_id=? and observed_at between ? and ? order by id',
                                (rid,m['started_at'],m['ends_at'])):
                f=json.loads(rr[0]).get('frame') or {}; at=f.get('observed_at')
                if not at or f.get('error') or not m['started_at']<=at<m['ends_at']-10 or int(at//5) in seen:continue
                quotes=f.get('quotes') or {}; ref=f.get('reference') or {}; px=f.get('price') or {}
                if not ref.get('protocol_verified') or not ref.get('ready') or px.get('target_price_fallback'):continue
                pair=[]
                for side in ('Up','Down'):
                    b=quotes.get(side) or {}
                    keys=('best_bid','bid_size','best_ask','ask_size','min_order_size','source_ms','received_ms','tick_size')
                    if not all(b.get(k) for k in keys) or not all(0<=at*1000-b[k]<=3000 for k in ('source_ms','received_ms')):break
                    if b.get('token_id')!=m[side.lower()+'_token'] or not 0<b['best_bid']<=b['best_ask']<1:break
                    pair.append([b[k] for k in keys])
                twap=(ref.get('latest') or {}).get('price.crypto.twap') or {}
                if len(pair)!=2 or not twap.get('fresh') or not all(twap.get(k) for k in ('source_ms','received_ms','price')):continue
                if not all(0<=at*1000-twap[k]<=4000 for k in ('source_ms','received_ms')) or not px.get('target_price'):continue
                seen.add(int(at//5))
                emit('q',rid,at,px['target_price'],twap['source_ms'],twap['received_ms'],twap['price'],pair)
        d.close()
    pths=[BASE/'data/polybot2other-real-btc.sqlite3',*list((BASE/'data/strategy-experiments').glob('*.sqlite3')),
          *list((BASE/'main-r1/runs').glob('*/shadows/*/paper.sqlite3')),*list((BASE/'main-r1/runs').glob('*/portfolio/paper.sqlite3')),
          *list((BASE/'kelly-r1/runs/20261126-v1').glob('*/paper.sqlite3'))]
    for p in pths:
        d=ro(p); fields={r[1] for r in d.execute('pragma table_info(market_rounds)')}
        if {'outcome','settled_at','settlement_source','condition_id','up_token','down_token'}<=fields:
            for x in d.execute("""select round_id,condition_id,up_token,down_token,outcome,settled_at from market_rounds
                where symbol='BTC' and settlement_source='polymarket_official' and outcome in ('Up','Down')
                and ends_at<=settled_at and started_at>=? and ends_at<=? and settled_at<=?""",(START,END,OBSERVED)):
                emit('l',*x)
        d.close()
