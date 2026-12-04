"""Download the missing bid/ask ladders for the November contracts from the publisher.

The exchange hash checks for both reconstructed tokens guard the token mapping. The
historical model's original oracle and official resolution receipts are independent.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from hashlib import file_digest
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode

from books import BOOKS, PREVIOUS, ROOT, hour
ROOT_NOV=BOOKS/'november'
START=1795564800
STAMPS=range(START, START+120*3600,3600)
VALIDATORS=ROOT/'reports/twap-r2/validation'
sys.path.insert(0,str(VALIDATORS))
from october_frames import prepare_venue, vendor


def curl(url,path):
    subprocess.run(['curl','-fsSL','--retry','6','--retry-all-errors','--retry-delay','1',
                    '--connect-timeout','10','--max-time','150','-o',str(path),url],check=True)


def verified(path,spec):
    if path.stat().st_size != spec['size']:
        return False
    with path.open('rb') as handle:
        return file_digest(handle,'sha256').hexdigest() == spec['sha256']


def receive(url,dest,spec):
    # A timeout can leave a usable prefix. Keep it and resume byte-for-byte.
    with dest.with_suffix(dest.suffix+'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if dest.is_file():
            assert verified(dest,spec),dest
            return
        prefixes=[dest.with_suffix(dest.suffix+s) for s in ('.part','.prefetch')]
        part=max(prefixes,key=lambda p:p.stat().st_size if p.is_file() else -1)
        for attempt in range(12):
            if part.is_file() and part.stat().st_size>=spec['size']:
                if verified(part,spec):
                    part.replace(dest)
                    return
                part.unlink()
            transport=[]
            if os.environ.get('BTC_ARCHIVE_INTERFACE'):
                transport=['--interface',os.environ['BTC_ARCHIVE_INTERFACE']]
            if os.environ.get('BTC_ARCHIVE_ADDRESS'):
                transport+=['--resolve','dl.pendulumflow.com:443:'+os.environ['BTC_ARCHIVE_ADDRESS']]
            result=subprocess.run(['curl',*transport,'-fsSL','--connect-timeout','12','--max-time','600',
                '--speed-time','40','--speed-limit','2048','-C','-','-o',str(part),url])
            if result.returncode==33 and part.is_file():
                part.unlink()
            if not result.returncode and verified(part,spec):
                part.replace(dest)
                return
            time.sleep(min(1+attempt,5))
        raise IOError('Incomplete public archive '+url)


def sources(stamp, *, prefetch=False):
    day,h=hours(stamp); d=ROOT_NOV/day/h
    prefix=f'{day}T{h}'; base=f'https://dl.pendulumflow.com/v3.1/{day}/{h}'
    man=d/'manifest.json'
    if not man.exists():
        p=d/('manifest.prefetch' if prefetch else 'manifest.part')
        curl(f'{base}/{prefix}.manifest.json',p);json.loads(p.read_text());p.replace(man)
    fdict={f['file']:f for f in json.loads(man.read_text())['files']}
    book_file=prefix+'.crypto.bitcoin' if prefix+'.crypto.bitcoin.parquet' in fdict else prefix+'.crypto'
    pairs=[(book_file+'.parquet','capture.crypto.parquet'),(book_file+'.provenance.parquet','capture.crypto.provenance.parquet'),
           (prefix+'.twin_check.parquet','capture.twin_check.parquet')]
    digests={}
    for name,local in pairs:
        spec=fdict[name];dest=d/local
        receive(base+'/'+name,dest,spec)
        digests[name]=spec['sha256']
    return digests


def hours(stamp):
    moment=datetime.fromtimestamp(stamp,tz=timezone.utc)
    return moment.strftime('%Y-%m-%d'), moment.strftime('%H')


def contracts():
    import gzip
    official=json.loads((PREVIOUS/'nov-official.json').read_text())
    def get(i):
        slugs=[f'btc-updown-5m-{t}' for t in range(START+i*300,START+(i+24)*300,300)]
        dest=ROOT_NOV/f'gamma-{i}.json'
        if not dest.exists():
            url='https://gamma-api.polymarket.com/markets?'+urlencode({'slug':slugs,'closed':'true','limit':24},doseq=True)
            with tempfile.TemporaryDirectory(dir=ROOT_NOV) as tmp:
                p=Path(tmp)/'markets'; curl(url,p)
                result={}
                for m in json.loads(p.read_text()):
                    side=json.loads(m['outcomes']);token=json.loads(m['clobTokenIds']);price=json.loads(m['outcomePrices'])
                    cond,tokens,winner,rate,exp,minimum=official[m['slug']]
                    assert m['closed'] and m['conditionId']==cond and dict(zip(side,token))==tokens
                    assert side[price.index('1')]==winner and m['feeSchedule']['rate']==rate and m['feeSchedule']['exponent']==exp
                    assert m['orderMinSize']==minimum and m['cryptoMarketConfig']['id']=='btc-5m-twap-60'
                    result[m['slug']]=dict(condition=cond,sides=side,tokens=token,outcome_prices=price,
                        fees=dict(rate=rate,exponent=exp),minimum=minimum,config=m['cryptoMarketConfig'],
                        official_open=m['events'][0]['eventMetadata']['priceToBeat'])
                assert set(result)==set(slugs)
                p.write_text(json.dumps(result,separators=(',',':')));p.replace(dest)
        return json.loads(dest.read_text())
    full={}
    with ThreadPoolExecutor(6) as pool:
        for block in pool.map(get,range(0,1440,24)):
            full.update(block)
    assert len(full)==1440
    (ROOT_NOV/'official.json').write_text(json.dumps(full,separators=(',',':')))
    for stamp in STAMPS:
        day,h=hours(stamp); dest=ROOT_NOV/day/h;dest.mkdir(parents=True,exist_ok=True)
        ids=[f'btc-updown-5m-{t}' for t in range(stamp,stamp+3600,300)]
        (dest/'official.json').write_text(json.dumps({k:full[k] for k in ids}))
    return full


def one(stamp):
    day,h=hours(stamp); d=ROOT_NOV/day/h
    target=BOOKS/(day+'T'+h+'.gz')
    if target.exists() and (d/'hashes.json').exists():return str(target.name)
    digests=sources(stamp)
    if not (d/'received-events.parquet').exists():
        contracts=json.loads((d/'official.json').read_text())
        c=vendor.connect('550MB',1)
        ids=[bytes.fromhex(v['condition'][2:]) for v in contracts.values()]
        raw=d/'capture.crypto.parquet'
        stored=dict(c.execute('select market,list(distinct asset_id) from read_parquet(?) where market in (select unnest(?)) and mirror_dropped group by market',[str(raw),ids]).fetchall())
        c.execute('create table matching(market blob,canonical_token blob,complement_token blob)')
        for v in contracts.values():
            key=bytes.fromhex(v['condition'][2:]); tokens=[int(t).to_bytes(32,'big') for t in v['tokens']]
            canon=stored.get(key,[])
            assert len(canon)<=1 and (not canon or canon[0] in tokens)
            t=canon[0] if canon else tokens[0]
            c.execute('insert into matching values(?,?,?)',[key,t,next(x for x in tokens if x!=t)])
        c.execute('copy matching to ? (format parquet)',[str(d/'token-map.parquet')]);c.close()
        prepare_venue(day,d)
    hour(d,destination=BOOKS,full_depth=True)
    assert target.is_file()
    (d/'hashes.json').write_text(json.dumps(digests,sort_keys=True))
    return target.name


if __name__=='__main__':
    ROOT_NOV.mkdir(exist_ok=True,parents=True)
    if sys.argv[1]=='metadata':
        contracts()
    else:
        subset=list(STAMPS) if len(sys.argv)==2 else [STAMPS[int(v)] for v in sys.argv[2:]]
        failures=[]
        prefetch=sys.argv[1]=='prefetch'
        workers=int(os.environ.get('BTC_ARCHIVE_WORKERS','28' if prefetch else '5'))
        with ThreadPoolExecutor(workers) as pool:
            jobs={(pool.submit(sources,t,prefetch=True) if prefetch else pool.submit(one,t)):t for t in subset}
            for i,j in enumerate(as_completed(jobs),1):
                try:
                    result=j.result()
                    print('hour',i,len(jobs),hours(jobs[j]) if prefetch else result,flush=True)
                except Exception as e:
                    print('ERROR',hours(jobs[j]),repr(e),flush=True);failures.append((jobs[j],repr(e)))
        if failures: raise RuntimeError(failures)
