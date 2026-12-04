"""Read checksum-pinned independent venue captures and time-aligned local Chainlink data."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import csv
import gzip
import json
import sqlite3
from urllib.parse import urlencode
from freeze_market_data import DEST,HERE,ROOT,curl,digest

OUT=DEST/'october'
DAYS=('2026-10-29','2026-10-30','2026-10-31')
HOUR=12
VENDOR_SHA='cb8e83adeacf4ba5cf1bb6769e985b13a5be2e82c8aa7db5f9c7f4aaa9437c91'


def ensure_decoder():
    OUT.mkdir(parents=True,exist_ok=True)
    path=OUT/'vendor_quickstart.py'
    if not path.exists():
        curl('https://dl.pendulumflow.com/v3.1/tools/b9ea8f4a/quickstart.py','-o',str(path))
    if digest(path)!=VENDOR_SHA: raise ValueError('PendulumFlow decoder SHA256 changed')


def get_inputs(day,hour=HOUR,location=None):
    prefix=f'{day}T{hour:02d}'
    base=f'https://dl.pendulumflow.com/v3.1/{day}/{hour:02d}'
    man=json.loads(curl(f'{base}/{prefix}.manifest.json'))
    location=location or (OUT/day)
    location.mkdir(parents=True,exist_ok=True)
    (location/'manifest.json').write_text(json.dumps(man,sort_keys=True,indent=1)+'\n')
    targets=[x for x in man['files'] if x['category']=='crypto' and x['role'] in ('lean','provenance') or x['role']=='twin_check']
    for f in targets:
        path=location/f['file']
        if not path.exists() or digest(path)!=f['sha256']:
            part=path.with_suffix('.part')
            curl(f'{base}/{f["file"]}','-o',str(part))
            if digest(part)!=f['sha256']: raise ValueError(f'Bad archive SHA256 {path}')
            part.replace(path)
        print(day,f['role'],f['size'],flush=True)
    start=int(datetime.fromisoformat(f'{day}T{hour:02d}:00:00+00:00').timestamp())
    slugs=[f'btc-updown-5m-{start+i*300}' for i in range(12)]
    q=urlencode({'slug':slugs,'limit':30,'closed':'true'},doseq=True)
    official={r['slug']:dict(condition=r['conditionId'], sides=json.loads(r['outcomes']),
             tokens=json.loads(r['clobTokenIds']),fees=r['feeSchedule'],fees_enabled=r['feesEnabled'],
             minimum=r['orderMinSize'],tick=r['orderPriceMinTickSize'],start_tick=r.get('orderPriceMinTickSize'),
             official_open=r['events'][0]['eventMetadata']['priceToBeat'],outcome_prices=json.loads(r['outcomePrices']),
             closed_at=r.get('closedTime'),config=r['cryptoMarketConfig'],resolution_source=r['resolutionSource'])
             for r in json.loads(curl('https://gamma-api.polymarket.com/markets?'+q))}
    if set(official)!=set(slugs): raise ValueError('Incomplete Gamma join '+day)
    (location/'official.json').write_text(json.dumps(official,sort_keys=True,indent=1)+'\n')
    ref=ROOT/'data/live-accounts/market.references.sqlite3'
    with sqlite3.connect(f'file:{ref}?mode=ro&immutable=1',uri=True) as db:
        readings=db.execute('select channel,source_ms,exact_price,received_ms,snapshot from reference_ticks where source_ms between ? and ? order by source_ms,channel',
                            ((start-32*60)*1000,(start+3600)*1000)).fetchall()
    with gzip.open(location/'oracle.csv.gz','wt',newline='') as output:
        w=csv.writer(output)
        w.writerow(['channel','source_ms','exact_price','received_ms','snapshot'])
        w.writerows(readings)
    source_paths=[location/x['file'] for x in targets]+[location/x for x in ('manifest.json','official.json','oracle.csv.gz')]
    return (day,{'slug_count':len(official),'files':{x.name:digest(x) for x in source_paths}})

if __name__=='__main__':
    with ThreadPoolExecutor(3) as pool: manifest=dict(pool.map(get_inputs,DAYS))
    (HERE/'october-source-manifest.json').write_text(json.dumps(manifest,sort_keys=True,indent=2)+'\n')
