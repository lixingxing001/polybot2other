"""Collect the reserved markets and reconstruct their books with the previous study's decoder."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from datetime import datetime, timezone
import gzip
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
from urllib.parse import urlencode

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1]
DAY='2026-11-30'
FRESH=ROOT/'data/backtest-cache/btc-entry-calibration-20261201'
FRESH_HOURS=12
FRESH_START=int(datetime.fromisoformat(DAY).replace(tzinfo=timezone.utc).timestamp())
sys.path.insert(0,str(HERE.parent/'btc-all-strategies-20261130'))
HOURS=[FRESH/'november'/DAY/f'{i:02}' for i in range(FRESH_HOURS)]


def get(url, args):
    route=[]
    if 'dl.pendulumflow.com' in url and os.getenv('BTC_ARCHIVE_INTERFACE'):
        route=['--interface',os.environ['BTC_ARCHIVE_INTERFACE']]
        if os.getenv('BTC_ARCHIVE_ADDRESS'):
            route+=['--resolve','dl.pendulumflow.com:443:'+os.environ['BTC_ARCHIVE_ADDRESS']]
    return subprocess.check_output(['curl',*route,'-fsSL','--retry','4','--retry-all-errors',
        '--connect-timeout','8','--max-time','120',*args,url])


def metadata(hour):
    path=HOURS[hour]
    path.mkdir(parents=True,exist_ok=True)
    ids=[f'btc-updown-5m-{FRESH_START+hour*3600+i*300}' for i in range(12)]
    query=urlencode({'slug':ids,'closed':'true','limit':12},doseq=True)
    filed=path/'official.json'
    if not filed.exists():
        rows=json.loads(get('https://gamma-api.polymarket.com/markets?'+query,[]))
        data={}
        for v in rows:
            assert v['closed'] and v['feesEnabled'] and v['cryptoMarketConfig']['id']=='btc-5m-twap-60'
            entry=dict(condition=v['conditionId'],sides=json.loads(v['outcomes']),tokens=json.loads(v['clobTokenIds']),
                outcome_prices=json.loads(v['outcomePrices']),fees=v['feeSchedule'],minimum=v['orderMinSize'],
                config=v['cryptoMarketConfig'],official_open=v['events'][0]['eventMetadata']['priceToBeat'])
            assert entry['sides']==['Up','Down'] and sorted(entry['outcome_prices'])==['0','1']
            assert entry['fees']['rate']>=0 and entry['fees']['exponent']==1 and entry['official_open']>0
            data[v['slug']]=entry
        assert set(data)==set(ids)
        filed.write_text(json.dumps(data,separators=(',',':')))
    base=f'https://dl.pendulumflow.com/v3.1/{DAY}/{hour:02}'
    prefix=f'{DAY}T{hour:02}'
    manifest=path/'manifest.json'
    if not manifest.exists():
        raw=get(f'{base}/{prefix}.manifest.json',[])
        json.loads(raw)
        manifest.write_bytes(raw)
    specs={s['file']:s for s in json.loads(manifest.read_bytes())['files']}
    result=[]
    for kind in ('crypto','crypto.provenance','twin_check'):
        name=prefix+'.'+kind.replace('crypto','crypto.bitcoin')+'.parquet'
        spec=specs[name]
        result.append((f'{base}/{name}',path/('capture.'+kind+'.parquet'),spec))
    return result


def receive_file(job):
    url,dest,spec=job
    digest=spec['sha256'];size=spec['size']
    if dest.exists():
        with dest.open('rb') as f:assert dest.stat().st_size==size and file_digest(f,'sha256').hexdigest()==digest
        return
    with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
        root=Path(folder)
        def receive(start):
            stop=min(start+4000000,size)-1
            part=root/str(start);headers=root/(str(start)+'.headers')
            get(url,['--range',f'{start}-{stop}','-D',str(headers),'-o',str(part)])
            assert part.stat().st_size==stop+1-start
            assert re.search(r'(?im)^content-range:\s*bytes '+f'{start}-{stop}/{size}'+r'\s*$',headers.read_text())
            return part
        with ThreadPoolExecutor(5) as chunks:
            pieces=list(chunks.map(receive,range(0,size,4000000)))
        full=root/'complete'
        with full.open('wb') as f:
            for p in pieces:f.write(p.read_bytes())
        with full.open('rb') as f:assert full.stat().st_size==size and file_digest(f,'sha256').hexdigest()==digest
        full.replace(dest)


def prepare_books():
    import nov_data
    with ThreadPoolExecutor(6) as tasks:
        batches=list(tasks.map(metadata,range(FRESH_HOURS)))
    official={}
    for p in HOURS:official.update(json.loads((p/'official.json').read_bytes()))
    assert len(official)==12*FRESH_HOURS
    (FRESH/'november'/'official.json').write_text(json.dumps(official,separators=(',',':')))
    nov_data.BOOKS=FRESH
    nov_data.ROOT_NOV=FRESH/'november'
    def build(hour):
        for job in batches[hour]:receive_file(job)
        return nov_data.one(FRESH_START+hour*3600)
    with ThreadPoolExecutor(4) as tasks:
        for job in as_completed([tasks.submit(build,h) for h in range(FRESH_HOURS)]):
            print('checked',job.result(),flush=True)


def capture():
    # The registered tunnel supplies authentication through its normal helper.
    # Only the two public oracle channels and official Paper resolution receipts are read.
    import importlib.util
    spec=importlib.util.spec_from_file_location('access',ROOT/'tools/server-access/server.py')
    access=importlib.util.module_from_spec(spec);spec.loader.exec_module(access)
    target=access.registered()
    command=[access.SSH,'-T','-p',str(target['port']),'-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=12',
        '-o','NumberOfPasswordPrompts=1','-o','LogLevel=ERROR','-o','ProxyCommand='+shlex.quote(str(target['proxy']))+' %h %p',
        target['user']+'@'+target['host'],'python3 -']
    bundle=FRESH/'public-observations.json.gz'
    start=FRESH_START;end=start+FRESH_HOURS*3600
    if not bundle.exists():
        code=(HERE/'read_public.py').read_text()
        part=bundle.with_suffix('.tmp')
        with part.open('wb') as output:
            subprocess.run(command,input=(f'START={start}\nEND={end}\n'+code).encode(),stdout=output,
                env={**os.environ,'SSH_ASKPASS':str(target['askpass']),'DISPLAY':':0','SSH_ASKPASS_REQUIRE':'force'},
                start_new_session=True,timeout=120,check=True)
        json.loads(gzip.decompress(part.read_bytes()))
        part.replace(bundle)
    data=json.loads(gzip.decompress(bundle.read_bytes()))
    refs=data['refs'];labels=data['labels']
    assert len(labels)==FRESH_HOURS*12
    for label in labels:
        s=int(label[0].rsplit('-',1)[1])
        assert start<=s<end and label[-1]>=s+300
    with gzip.open(FRESH/'nov-labels.jsonl.gz','wt') as f:
        for row in labels:f.write(json.dumps(row,separators=(',',':'))+'\n')
    def write(file,rows):
        with gzip.open(file,'wt',newline='') as f:
            w=csv.writer(f);w.writerow(['channel','source_ms','exact_price','received_ms','snapshot']);w.writerows(rows)
    write(FRESH/'nov-oracle.csv.gz',refs)
    for i,p in enumerate(HOURS):
        p.mkdir(parents=True,exist_ok=True)
        begin=start+i*3600
        rows=[r for r in refs if (begin-32*60)*1000 <= r[1] < (begin+3600)*1000]
        assert len({r[0] for r in rows})==2
        write(p/'oracle.csv.gz',rows)
    print(len(refs),'public reference observations,',len(labels),'official settlement receipts',flush=True)


if __name__=='__main__':
    assert (HERE/'protocol.json').exists()
    FRESH.mkdir(parents=True,exist_ok=True)
    {'capture':capture,'books':prepare_books}[sys.argv[1]]()
