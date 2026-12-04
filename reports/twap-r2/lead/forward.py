"""Replay new production collector records after the old training/validation data cutoff."""
from collections import Counter,defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from urllib.parse import urlencode

import replay as fixed
import replay_twap as data
from fetch import read, REST
from october import attribution

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[2]; OUT=HERE/'forward'
LEGACY=ROOT/'reports/strategy-backtest-20261128/btc'
LOCKED=int(datetime.fromisoformat('2026-11-29T02:45:54+08:00').timestamp()*1000)
def checksum(path):return hashlib.sha256(path.read_bytes()).hexdigest()

def quotes():
    frozen=json.loads((HERE/'frozen.json').read_bytes())
    assert frozen['rule']=='L1' and frozen['replay_sha256']==checksum(HERE/'replay.py')
    sys.path.append(str(LEGACY))
    spec=importlib.util.spec_from_file_location('legacy_prep',LEGACY/'prepare.py')
    original=importlib.util.module_from_spec(spec); spec.loader.exec_module(original)
    with gzip.open(OUT/'host.jsonl.gz','rt') as host, gzip.open(OUT/'reference.jsonl.gz','wt') as ref, \
            gzip.open(OUT/'frames.jsonl.gz','wt') as frame,gzip.open(OUT/'labels.jsonl.gz','wt') as label, \
            gzip.open(OUT/'spot.csv.gz','wt',newline='') as spot,gzip.open(OUT/'snapshot-ms.csv.gz','wt') as flags:
        writer=csv.writer(spot); counts=Counter()
        for line in host:
            tag,*r=json.loads(line)
            counts[tag]+=1
            if tag=='window': start,end,collected=r
            elif tag=='v':ref.write(line)
            elif tag=='t':ref.write(json.dumps([tag,*r[:3]])+'\n')
            elif tag=='s':
                writer.writerow(r[:3])
                if r[3]:flags.write(str(r[0])+'\n')
            elif tag in ('q','m'): frame.write(line)
            elif tag=='l': label.write(json.dumps(r)+'\n')
            else: raise ValueError(tag)
    original.END=end
    path=OUT/'direction-input.jsonl.gz'
    count=original.main(OUT,path)
    return frozen,start,end,collected,count,counts

def download_step(pair):
    start,seconds=pair
    u=REST+'?'+urlencode(dict(symbol='BTCUSDT',interval='1s',startTime=start*1000,
         endTime=(start+seconds)*1000-1,limit=seconds))
    body=read(u)
    v=json.loads(body)
    assert len(v)==seconds and all(r[0]==(start+i)*1000 and r[6]==r[0]+999 for i,r in enumerate(v))
    return [(r[0]//1000,r[4]) for r in v],dict(url=u,count=len(v),sha256=hashlib.sha256(body).hexdigest())

def main():
    frozen,start,end,collected,count,counts=quotes()
    first=start-15
    chunks=[(s,min(1000,end-s)) for s in range(first,end,1000)]
    with ThreadPoolExecutor(4) as workers:data_rows=list(workers.map(download_step,chunks))
    with gzip.open(OUT/'binance.csv.gz','wt',newline='') as f:
        w=csv.writer(f)
        for rows,_ in data_rows:w.writerows(rows)
    fixed.HERE=OUT; fixed.BOOKS=OUT/'direction-input.jsonl.gz'; fixed.SPOT=OUT/'spot.csv.gz'
    fixed.FLAGS=OUT/'snapshot-ms.csv.gz'; fixed.WINDOWS['test']=('2026-11-28','2026-11-29')
    markets,original_events=data.load_events(fixed.BOOKS)
    slugs=[f'btc-updown-5m-{s}' for s in range(start,end,300)]
    # Markets may have just ended. Do not require closed=true in order to verify the published fee rule.
    official={}
    for i in range(0,len(slugs),12):
        group=slugs[i:i+12]
        official_rows=[]
        for closed in ('true','false'):
            url='https://gamma-api.polymarket.com/markets?'+urlencode({'slug':group,'limit':30,'closed':closed},doseq=True)
            official_rows.extend(json.loads(read(url)))
        for m in official_rows:
            fee=m['feeSchedule']; tokens=json.loads(m['clobTokenIds'])
            assert m['feesEnabled'] and fee['takerOnly'] and fee['exponent']==1
            assert json.loads(m['outcomes'])==['Up','Down']
            assert m['cryptoMarketConfig']['id']=='btc-5m-twap-60'
            slug=m['slug']
            if slug in markets:
                local=markets[slug]
                assert [local['up'],local['down']]==tokens and local['condition']==m['conditionId']
            official[slug]=dict(fee=fee['rate'],tokens=tokens,minimum=m['orderMinSize'])
    assert set(official)==set(slugs)
    fee_set={m['fee'] for m in official.values()}
    assert len(fee_set)==1
    data.FEE_RATE=fee_set.pop()
    (OUT/'fee-settings.json').write_text(json.dumps(official,indent=1)+'\n')
    events,_=fixed.prepare('test')
    results=[]
    for control in (False,True):
        for scenario in fixed.SCENARIOS:
            s,rows=fixed.simulate(events,'L1',scenario,control)
            s.update(attribution(rows,events))
            s['intents_in_fills_after_lock']=sum(r['action']=='BUY' and r['intent_ms']>=LOCKED for r in rows)
            assert all(r['gross']+r['fee']<=10000000 for r in rows if r['action']=='BUY')
            if rows:
                with (OUT/f"{'control' if control else 'lead'}-{scenario}-fills.csv").open('w',newline='') as f:
                    w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
            results.append(s)
    market_quotes={m['slug'] for _,m,_,left,_,_,_ in events if left is not None}
    market_model={m['slug'] for _,m,_,left,p,_,_ in events if left is not None and 'p_up'in p}
    resolved={m['slug'] for _,m,_,left,_,_,_ in events if left is None}
    result=dict(start=start,end=end,label_observation_cutoff=collected,actual_parameter_lock_ms=LOCKED,
       markets_requested=len(slugs),markets_found=len(markets),markets_priced=len(market_quotes),
       markets_modeled=len(market_model),markets_official=len(resolved),absent_labels=sorted(set(slugs)-resolved),
       quote_frames=sum(r[3] is not None for r in events),model_frames=sum(r[3] is not None and 'p_up'in r[4] for r in events),
       model_frames_observed_after_lock=sum(r[3] is not None and 'p_up'in r[4] and r[0]>=LOCKED for r in events),
       source=count,source_counts=counts,frozen=frozen,fee_rate=data.FEE_RATE,
       binance_public_sources=[r for _,r in data_rows],results=results,
       input_sha256={f.name:checksum(f) for f in (OUT/'host.jsonl.gz',fixed.BOOKS,fixed.SPOT,fixed.FLAGS,OUT/'binance.csv.gz',OUT/'fee-settings.json')})
    print({k:v for k,v in result.items() if k in ('markets_requested','markets_found','markets_priced','markets_modeled','markets_official','quote_frames','model_frames','fee_rate')})
    for r in results:print(r['control'],r['scenario'],r['entries'],r['realized'],r['open_cost'])
    (OUT/'results.json').write_text(json.dumps(result,indent=2,ensure_ascii=False)+'\n')
if __name__=='__main__':main()
