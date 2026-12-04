"""Retrieve pinned venue feed shards and per-market official resolution contract."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import subprocess
from urllib.parse import urlencode
import polars as pl

ROOT=Path(__file__).resolve().parents[3]
CACHE=ROOT/'data/backtest-cache/pmdata/92fb114'
DST=ROOT/'data/backtest-cache/optimization-20261129/fixing'
DST.mkdir(parents=True,exist_ok=True)
REPO='mileswangs/polymarket-btc-updown-5m-orderbook-tick-data'
REV='92fb1141c220c54587ad0efbbf9963b442acd4e1'
DAYS=[f'2026-08-{d}' for d in range(14,22)]

def curl(url,*opts):
    return subprocess.check_output(['curl','-fsSL','--max-time','80','--retry','3','--retry-all-errors',*opts,url])

def get(day,kind):
    folder=f'{kind}/date={day}'
    meta=json.loads(curl(f'https://huggingface.co/api/datasets/{REPO}/tree/{REV}/{folder}'))[0]
    dest=CACHE/meta['path']
    dest.parent.mkdir(parents=True,exist_ok=True)
    if not dest.exists():
        tmp=dest.with_suffix('.fixing-tmp')
        curl(f'https://huggingface.co/datasets/{REPO}/resolve/{REV}/{meta["path"]}?download=true','-o',str(tmp))
        if hashlib.sha256(tmp.read_bytes()).hexdigest()!=meta['lfs']['oid']:raise ValueError(dest)
        tmp.replace(dest)
    return (meta['path'],meta['lfs']['oid'])

def gamma(day):
    path=DST/f'{day}-contract.json'
    if path.exists():return
    slugs=pl.read_parquet(CACHE/'markets.parquet').filter(pl.col('start_time').dt.strftime('%Y-%m-%d')==day)['market_slug'].to_list()
    def batch(ss):
        q=urlencode({'closed':'true','limit':'50','slug':ss},doseq=True)
        return {m['slug']:{'source':m['resolutionSource'],'config':m.get('cryptoMarketConfig'),'min':m['orderMinSize'],
                           'enabled':m['feesEnabled'],'fee':m['feeSchedule'],'condition':m['conditionId'],
                           'tokens':m['clobTokenIds'],'sides':m['outcomes'],'prices':m['outcomePrices']} for m in json.loads(
            curl('https://gamma-api.polymarket.com/markets?'+q))}
    with ThreadPoolExecutor(3) as ex:
        parts=ex.map(batch,[slugs[i:i+30] for i in range(0,len(slugs),30)])
        rows={k:v for part in parts for k,v in part.items()}
    path.write_text(json.dumps(rows))
    return len(rows)

if __name__=='__main__':
    with ThreadPoolExecutor(8) as pool:
        jobs=[pool.submit(get,d,k) for d in DAYS for k in ('chainlink_streams','chainlink_streams_twap60s')]
        configs=[pool.submit(gamma,d) for d in DAYS]
        source=dict(j.result() for j in jobs)
        print([(d,j.result()) for d,j in zip(DAYS,configs)])
    (Path(__file__).parent/'fix-inputs.json').write_text(json.dumps({'repo':REPO,'rev':REV,'files':source},indent=2)+'\n')
