"""Pin unused August Up-token order flow, Chainlink reports and official contracts."""
import concurrent.futures
import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
DEST = ROOT / 'data/backtest-cache/twap-r2'
REV = '92fb1141c220c54587ad0efbbf9963b442acd4e1'
REPO = 'mileswangs/polymarket-btc-updown-5m-orderbook-tick-data'
DAYS = ['2026-08-08','2026-08-09','2026-08-10']
TYPES = ('l2','trades','chainlink_streams','chainlink_streams_twap60s')


def curl(url, *opts):
    return subprocess.check_output(['curl','--fail','--silent','--show-error','--location',
                                   '--retry','6','--retry-all-errors','--retry-delay','2','--connect-timeout','20','--max-time','280',*opts,url])


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()


def shard(kind, date):
    folder=f'{kind}/date={date}'
    data=json.loads(curl(f'https://huggingface.co/api/datasets/{REPO}/tree/{REV}/{folder}'))[0]
    dest=DEST/data['path']
    dest.parent.mkdir(parents=True,exist_ok=True)
    oid=data['lfs']['oid']
    if not dest.exists() or digest(dest)!=oid:
        transfer=dest.with_suffix('.part')
        curl(f'https://huggingface.co/datasets/{REPO}/resolve/{REV}/{data["path"]}?download=true',
             '-o',str(transfer))
        if digest(transfer)!=oid: raise ValueError(f'Invalid object hash {dest}')
        transfer.replace(dest)
    print(data['path'],dest.stat().st_size,flush=True)
    return str(dest.relative_to(DEST)),oid


def contracts(date):
    start=int(datetime.fromisoformat(date).replace(tzinfo=timezone.utc).timestamp())
    slugs=[f'btc-updown-5m-{start+i*300}' for i in range(288)]
    batches=[slugs[i:i+30] for i in range(0,len(slugs),30)]
    def fetch(batch):
        q=urlencode({'closed':'true','limit':50,'slug':batch},doseq=True)
        data=json.loads(curl(f'https://gamma-api.polymarket.com/markets?{q}'))
        rows={}
        for row in data:
            event=row['events'][0]
            rows[row['slug']]=dict(condition_id=row['conditionId'],outcomes=json.loads(row['outcomes']),
                tokens=json.loads(row['clobTokenIds']),result_prices=json.loads(row['outcomePrices']),
                config=row['cryptoMarketConfig'],source=row['resolutionSource'],fee=row['feeSchedule'],
                fees_enabled=row['feesEnabled'],min_qty=row['orderMinSize'],tick=row['orderPriceMinTickSize'],
                official=event['eventMetadata'],closed=row['closed'])
        return rows
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        rows={k:v for values in pool.map(fetch,batches) for k,v in values.items()}
    if set(slugs)!=set(rows): raise ValueError(f'Incomplete official market catalog for {date}: {len(rows)}')
    dest=DEST/f'official-{date}.json'
    dest.write_text(json.dumps(rows,separators=(',',':'),sort_keys=True)+'\n')
    return dest.name,digest(dest)


if __name__=='__main__':
    jobs=[(kind,date) for date in DAYS for kind in TYPES]
    with concurrent.futures.ThreadPoolExecutor(7) as pool:
        futures=[pool.submit(shard,kind,date) for kind,date in jobs]
        futures.extend(pool.submit(contracts,date) for date in DAYS)
        hashes=dict(job.result() for job in futures)
    market_info=next(r for r in json.loads(curl(f'https://huggingface.co/api/datasets/{REPO}/tree/{REV}')) if r['path']=='markets.parquet')
    catalog=DEST/'markets.parquet'
    if not catalog.exists() or digest(catalog)!=market_info['lfs']['oid']:
        curl(f'https://huggingface.co/datasets/{REPO}/resolve/{REV}/markets.parquet','-o',str(catalog))
    if digest(catalog)!=market_info['lfs']['oid']: raise ValueError('Market catalog SHA')
    hashes[catalog.name]=digest(catalog)
    manifest=dict(resolution_clock='markets.parquet.resolved_received_at; markets without the original resolution receipt require independent confirmation',
                  dates=DAYS,timezone='UTC',selection='first three consecutive public dates before prior development',
                  source=f'https://huggingface.co/datasets/{REPO}/tree/{REV}',quote_outcomes=['Up'],
                  official='https://gamma-api.polymarket.com/markets',files=hashes)
    (HERE/'blind-data-manifest.json').write_text(json.dumps(manifest,indent=2,sort_keys=True)+'\n')
