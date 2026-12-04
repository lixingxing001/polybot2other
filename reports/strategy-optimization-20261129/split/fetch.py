"""Retrieve pinned PMData and public Gamma order settings for each market."""
import argparse
import concurrent.futures
import hashlib
import json
import subprocess
import tempfile
import shutil
from pathlib import Path
from urllib.parse import urlencode

import polars as pl

REPO = 'mileswangs/polymarket-btc-updown-5m-orderbook-tick-data'
REV = '92fb1141c220c54587ad0efbbf9963b442acd4e1'


def curl(url, *opts):
    return subprocess.check_output(['curl', '-fsSL', '--retry', '4', '--retry-all-errors', '--max-time', '300', *opts, url])


def fetch(root, day, kind):
    folder = f'{kind}/date={day}'
    meta = json.loads(curl(f'https://huggingface.co/api/datasets/{REPO}/tree/{REV}/{folder}'))[0]
    dest = root / meta['path']
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        tmp = dest.with_suffix('.part')
        url=f'https://huggingface.co/datasets/{REPO}/resolve/{REV}/{meta["path"]}'
        if meta['size']<24_000_000:
            curl(url+'?download=true', '-o', str(tmp))
        else:
            with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
                def get_part(start):
                    stop=min(start+16_000_000,meta['size'])
                    part=Path(temp)/str(start)
                    curl(url+f'?range={start}', '-r',f'{start}-{stop-1}', '-o',str(part))
                    if part.stat().st_size!=stop-start:
                        raise ValueError(f'incomplete {start}:{stop}')
                    return part
                with concurrent.futures.ThreadPoolExecutor(6) as pool, tmp.open('wb') as out:
                    for part in pool.map(get_part,range(0,meta['size'],16_000_000)):
                        with part.open('rb') as inp:
                            shutil.copyfileobj(inp,out)
        with tmp.open('rb') as f:
            if hashlib.file_digest(f,'sha256').hexdigest() != meta['lfs']['oid']:
                raise ValueError(f'checksum mismatch in {tmp}')
        tmp.replace(dest)
    print(day,kind,dest.stat().st_size,flush=True)
    return {'path': meta['path'], 'sha256':meta['lfs']['oid'], 'bytes':dest.stat().st_size}


def settings(root, day):
    dest = root / f'gamma-settings-{day}.json'
    if dest.exists():
        return
    meta = pl.read_parquet(root/'markets.parquet').filter(pl.col('start_time').dt.strftime('%Y-%m-%d')==day)
    slugs = meta['market_slug'].to_list()
    rows = {}
    for i in range(0, len(slugs), 30):
        query = urlencode({'closed':'true','limit':'50','slug':slugs[i:i+30]},doseq=True)
        for m in json.loads(curl('https://gamma-api.polymarket.com/markets?'+query)):
            rows[m['slug']]={'minimum':m['orderMinSize'],'last_tick':m['orderPriceMinTickSize'],
                             'fee_schedule':m['feeSchedule']}
    print(day,'settings',len(rows),flush=True)
    dest.write_text(json.dumps(rows,sort_keys=True))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root',type=Path)
    parser.add_argument('days',nargs='+')
    args=parser.parse_args()
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        jobs=[pool.submit(fetch,args.root,day,kind) for day in args.days for kind in ('trades','l2')]
        opts=[pool.submit(settings,args.root,day) for day in args.days]
        files=[j.result() for j in jobs]
        for j in opts: j.result()
    dest=Path(__file__).with_name(f'source-{args.days[0]}_{args.days[-1]}.json')
    dest.write_text(json.dumps({'repository':REPO,'revision':REV,'files':files},indent=2)+'\n')
