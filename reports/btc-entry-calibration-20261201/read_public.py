"""Read public market history on the Paper host with START and END supplied by the caller."""
from contextlib import closing
import gzip
import json
from pathlib import Path
import sqlite3
import sys

root=Path('/opt/edgepulse')

def connect(path):
    db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
    db.execute('pragma query_only=on')
    db.execute('begin')
    return db

with closing(connect(root/'data/live-accounts/market.references.sqlite3')) as db:
    refs=db.execute("""select channel,source_ms,exact_price,received_ms,snapshot from reference_ticks
        where channel in ('price.crypto','price.crypto.twap') and source_ms>=? and source_ms<?
        order by source_ms,channel""",((START-32*60)*1000,END*1000)).fetchall()

labels={}
paths=[root/'data/polybot2other-real-btc.sqlite3',root/'data/strategy-experiments/main_optimized.sqlite3']
paths.extend((root/'main-r1/runs').glob('*/portfolio/paper.sqlite3'))
paths.extend((root/'main-r1/runs').glob('*/shadows/MAIN/paper.sqlite3'))
paths.extend((root/'data/strategy-experiments').glob('*.sqlite3'))
for path in dict.fromkeys(paths):
    if not path.is_file():continue
    with closing(connect(path)) as db:
        if not db.execute("select 1 from sqlite_master where name='market_rounds'").fetchone():continue
        for slug,cond,up,down,winner,at in db.execute("""select round_id,condition_id,up_token,down_token,outcome,settled_at
            from market_rounds where symbol='BTC' and started_at>=? and started_at<?
            and settlement_source='polymarket_official' and outcome in ('Up','Down') and settled_at>=ends_at""",(START,END)):
            key=slug,cond,up,down
            old=labels.get(key)
            assert not old or old[0]==winner
            if old is None or at<old[1]:labels[key]=(winner,at)
out=dict(refs=refs,labels=[[*k,*v] for k,v in sorted(labels.items())])
sys.stdout.buffer.write(gzip.compress(json.dumps(out,separators=(',',':')).encode(),compresslevel=3))
