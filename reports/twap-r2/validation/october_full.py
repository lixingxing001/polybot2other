"""Pre-registered October 29-31 full days with the pilot's quote construction and checks."""
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from collections import Counter
import csv
import gzip
import json
import os
from pathlib import Path
from freeze_market_data import DEST,HERE,curl,digest
from october_sources import DAYS,get_inputs,OUT
from october_frames import pack_hour,prepare_venue,vendor,quoted

FULL=DEST/'october-full'
FIRST=datetime(2026,10,29,tzinfo=timezone.utc)
HOURS=[FIRST+timedelta(hours=i) for i in range(72)]


def folder(ts):
    return FULL/ts.strftime('%Y-%m-%d/%H')


def receipts(lean):
    c=vendor.connect('1GB',1)
    rows=c.execute(f"select hex(market),hex(winning_asset_id),winning_outcome,greatest(epoch_ms(timestamp),epoch_ms(timestamp)+recv_lag_ms) from {quoted(lean)} where event_type='market_resolved' and recv_lag_ms is not null").fetchall()
    c.close()
    return rows


def fetch(ts):
    day=ts.date().isoformat();d=folder(ts);d.mkdir(parents=True,exist_ok=True)
    if ts.hour==12:
        original=OUT/day
        for src in original.iterdir():
            dst=d/src.name
            if src.is_file() and not dst.exists():os.link(src,dst)
    if not (d/'source.json').exists():
        _,info=get_inputs(day,ts.hour,d)
        (d/'source.json').write_text(json.dumps(info,sort_keys=True)+'\n')
    if not (d/'resolutions.json').exists():
        raw=next(d.glob('*.crypto.parquet'))
        (d/'resolutions.json').write_text(json.dumps(receipts(raw))+'\n')
    # These hash-identical token maps are common to many consecutive hours.
    item=json.loads((d/'manifest.json').read_text())['canonical_token_map']
    cache=FULL/(item['sha256']+'.parquet');part=cache.with_suffix(f'.{ts:%d%H}.part')
    if not cache.exists():
        curl('https://dl.pendulumflow.com/'+item['object'],'-o',str(part))
        if digest(part)!=item['sha256']:raise ValueError('Canonical map SHA')
        part.replace(cache)
    dst=d/'token-map.parquet'
    if not dst.exists():os.link(cache,dst)
    return ts


def process(ts):
    day=ts.date().isoformat();d=folder(ts)
    if (d/'frames.json.gz').exists():return
    if not (d/'received-events.parquet').exists():prepare_venue(day,d)
    with gzip.open(d/'oracle.csv.gz','rt') as f:oracle=list(csv.DictReader(f))
    official=json.loads((d/'official.json').read_text())
    frames,coverage=pack_hour(d,{},official,oracle)
    coverage.pop('official_receipt_unavailable',None)
    (d/'coverage.json').write_text(json.dumps(coverage)+'\n')
    spool=d/'frames.json.gz'
    with gzip.open(spool.with_suffix('.tmp'),'wt') as f:
        json.dump(frames,f,separators=(',',':'))
    spool.with_suffix('.tmp').replace(spool)
    print(ts,'frames',coverage,flush=True)


def trailing():
    t=HOURS[-1]+timedelta(hours=1);d=folder(t);d.mkdir(parents=True,exist_ok=True)
    dest=d/'resolutions.json'
    if dest.exists():return
    base='https://dl.pendulumflow.com/v3.1/'+t.strftime('%Y-%m-%d/%H/')
    man=json.loads(curl(base+t.strftime('%Y-%m-%dT%H.manifest.json')))
    records=[x for x in man['files'] if x['category']=='crypto' and x['role']=='lean']
    if len(records)!=1:raise ValueError(records)
    f=records[0];p=d/f['file']
    curl(base+f['file'],'-o',str(p))
    if digest(p)!=f['sha256']:raise ValueError('Trailing-hour SHA')
    dest.write_text(json.dumps(receipts(p))+'\n')
    (d/'source.json').write_text(json.dumps(f,sort_keys=True)+'\n')


def assemble(times,output):
    output.mkdir(parents=True,exist_ok=True)
    reports={};official={};fixtures=[];seen={};spot={};flags=set()
    for ts in times:
        d=folder(ts); official.update(json.loads((d/'official.json').read_text()))
        with gzip.open(d/'frames.json.gz','rt') as f: fixtures.extend(json.load(f))
        with gzip.open(d/'oracle.csv.gz','rt') as f:
            for r in csv.DictReader(f):
                if r['channel']!='price.crypto':continue
                src=int(r['source_ms']);key=(r['received_ms'],r['exact_price'])
                if src in spot and spot[src]!=key:raise ValueError('Historical price conflict')
                spot[src]=key
                if int(r['snapshot']):flags.add(src)
        reports[ts.isoformat()]=json.loads((d/'coverage.json').read_text())
    for ts in HOURS+[HOURS[-1]+timedelta(hours=1)]:
        r=folder(ts)/'resolutions.json'
        if r.exists():
            for market,token,outcome,at in json.loads(r.read_text()):
                if market not in seen or at<seen[market][0]:seen[market]=(at,token,outcome)
    missing=[]
    for row in fixtures:
        if row[0]!='m':continue
        slug=row[1];m=official[slug];winner=m['sides'][m['outcome_prices'].index('1')];c=m['condition'][2:].upper()
        if c not in seen:missing.append(slug);continue
        at,token,outcome=seen[c]
        if int(token,16)!=int(m['tokens'][m['sides'].index(winner)]) or outcome!=winner or at<row[3]*1000:
            raise ValueError('Settlement mismatch '+slug)
        row[-2:]=[winner,at/1000]
    with gzip.open(output/'direction-input.jsonl.gz','wt') as f:
        for r in fixtures:f.write(json.dumps(r,separators=(',',':'))+'\n')
    with gzip.open(output/'spot.csv.gz','wt',newline='') as f:
        csv.writer(f).writerows((s,*spot[s]) for s in sorted(spot))
    with gzip.open(output/'snapshot-ms.csv.gz','wt') as f:
        for s in sorted(flags):f.write(str(s)+'\n')
    (output/'official.json').write_text(json.dumps(official,sort_keys=True)+'\n')
    priced={r[1] for r in fixtures if r[0]=='q'}
    counts=Counter()
    for value in reports.values(): counts.update(value)
    report={'markets':len(official),'quoted_markets':len(priced),'verified_5s_frames':sum(r[0]=='q' for r in fixtures),
            'opening_unavailable':counts['opening_unavailable'],'no_eligible_quote_after_opening':len(official)-len(priced)-counts['opening_unavailable'],
            'official_receipt_missing':missing,'coverage_by_hour':reports,
            'files':{p:digest(output/p) for p in ('direction-input.jsonl.gz','spot.csv.gz','snapshot-ms.csv.gz','official.json')}}
    (output/'summary.json').write_text(json.dumps(report,indent=2)+'\n')
    return report


if __name__=='__main__':
    FULL.mkdir(exist_ok=True)
    futures=[];downloads=ThreadPoolExecutor(2)
    with ProcessPoolExecutor(2) as cpu:
        trailing_job=downloads.submit(trailing)
        pending={downloads.submit(fetch,t):t for t in HOURS}
        failures=[]
        for completed in as_completed(pending):
            try:
                ts=completed.result()
            except Exception as err:
                failures.append((pending[completed],str(err)))
                continue
            futures.append(cpu.submit(process,ts))
        trailing_job.result()
        for f in as_completed(futures): f.result()
        if failures: raise RuntimeError(f'Failed source hours {failures}')
    downloads.shutdown()
    counts={}
    for day in DAYS:
        counts[day]=assemble([t for t in HOURS if t.date().isoformat()==day],FULL/day)
    overall=assemble(HOURS,FULL)
    evidence={t.isoformat():json.loads((folder(t)/'source.json').read_text()) for t in HOURS}
    (HERE/'october-full-source-manifest.json').write_text(json.dumps(evidence,sort_keys=True,indent=1)+'\n')
    (HERE/'october-full-coverage.json').write_text(json.dumps(overall,indent=2)+'\n')
    print('Finished',len(overall['coverage_by_hour']),'hours',flush=True)
