"""冻结每笔实际委托附近的公共参考价格，仅从只读归档取数。"""
import gzip
import json
from pathlib import Path
import subprocess
import sys
HERE=Path(__file__).resolve().parent
db=json.load(gzip.open(HERE.parent/'ledger.json.gz','rt'))
items={o['trade_id']:[int(o['created_at'])-125,int(o['ends_at'])+4] for o in db['orders'] if o['trade_id']}
read_code="""
import json,sqlite3,gzip,sys
from pathlib import Path
p=Path('/opt/edgepulse/data/live-accounts/market.references.sqlite3')
c=sqlite3.connect(p.as_uri()+'?mode=ro',uri=True)
c.execute('pragma query_only=on');c.execute('begin')
out={}
for k,(lo,hi) in ITEMS.items():
 out[k]={}
 for label,channel in [('spot','price.crypto'),('twap','price.crypto.twap')]:
  out[k][label]=c.execute('select source_ms,received_ms,price,snapshot from reference_ticks where channel=? and source_ms between ? and ? order by source_ms',(channel,lo*1000,hi*1000)).fetchall()
c.close()
sys.stdout.buffer.write(gzip.compress(json.dumps(out,separators=(',',':')).encode(),compresslevel=3,mtime=0))
"""
helper=Path.home()/'.codex/backups/copy-wallet-20261210-etp0jv_3/ssh.py'
r=subprocess.run([sys.executable,str(helper),'python3','-'],input=('ITEMS='+repr(items)+'\n'+read_code).encode(),stdout=subprocess.PIPE,check=True,timeout=200)
out=json.loads(gzip.decompress(r.stdout))
assert len(out)==len(items)
(HERE/'ticks.json.gz').write_bytes(r.stdout)
print('trades',len(out),'bytes',len(r.stdout))
