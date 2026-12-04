"""Feed frozen L1 with identity-checked Outcometick or vendor cross-token capture."""
import argparse
import csv
import gzip
import hashlib
import importlib.util
import io
import json
import math
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from zipfile import ZipFile
from concurrent.futures import ThreadPoolExecutor

from fetch import read, URL
import replay as fixed
import replay_twap as data

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
OCT = ROOT / 'data/backtest-cache/twap-r2/october'
ORIGINAL = ROOT / 'reports/strategy-optimization-20261129/direction/twap-october/replay.py'
spec = importlib.util.spec_from_file_location('outcometick_source', ORIGINAL)
outcometick = importlib.util.module_from_spec(spec)
spec.loader.exec_module(outcometick)


def binance(day):
    name = f'BTCUSDT-1s-{day}.zip'
    other = ROOT / 'data/backtest-cache/optimization-20261129/binance-1s' / name
    own = HERE / 'oct-binance-source' / name
    if other.is_file():
        body = other.read_bytes()
    elif own.is_file():
        body = own.read_bytes()
    else:
        body = read(URL + name)
    digest = hashlib.sha256(body).hexdigest()
    assert read(URL + name + '.CHECKSUM').decode().split()[0] == digest
    if not other.exists() and not own.exists():
        own.parent.mkdir(exist_ok=True)
        own.write_bytes(body)
    with ZipFile(io.BytesIO(body)) as z, z.open(z.namelist()[0]) as src:
        records = [(int(r[0])//1_000_000, float(r[4])) for r in csv.reader(io.TextIOWrapper(src))]
    assert len(records) == 86400 and all(b[0] == a[0]+1 for a,b in zip(records,records[1:]))
    return day, records, digest


def oct18_archive(dest):
    src = outcometick
    file = src.unique
    marketfile, bookfile, spotfile, targetfile = [file(n) for n in (
        'BTC-5m-markets','BTC-5m-book','BTCUSD-prices','BTCUSD-twap60s-prices')]
    markets, settlements = src.metadata(marketfile)
    assert len(markets)==len(settlements)==288
    winners = {slug:(res,at) for at,_,slug,res in settlements}
    ticks = src.read_oracle(spotfile)
    spot, flags = dest/'spot.csv.gz', dest/'snapshot-ms.csv.gz'
    with gzip.open(spot,'wt',newline='') as f:
        csv.writer(f).writerows((stamp,receive,price) for stamp,price,receive,_ in ticks)
    with gzip.open(flags,'wt'):
        pass
    opening = {t[0]:t for t in src.read_oracle(targetfile)}
    quotes = dest/'direction-input.jsonl.gz'
    frames=src.read_books(bookfile)
    first=next(frames,None)
    n=0
    with gzip.open(quotes,'wt') as out:
        for slug, m in sorted(markets.items(),key=lambda pair:pair[1]['start']):
            winner,resolved=winners[slug]
            out.write(json.dumps(['m',slug,m['start'],m['end'],m['condition'],m['up'],m['down'],winner,resolved/1000])+'\n')
            op=opening.get(m['start']*1000)
            active={}
            for at in range(m['end']*1000-120000,m['end']*1000,5000):
                while first and first[0]<=at:
                    _,row=first
                    first=next(frames,None)
                    t=row['event_ts_ms']
                    if row['slug']!=slug or t<at-src.BOOK_AGE_MS:continue
                    payload=row['payload']; token=row['asset_id']
                    assert token==payload['asset_id'] and t==int(payload['timestamp'])
                    assert row['event_type']==payload['event_type']=='book'
                    assert payload['market']==m['condition'] and token in (m['up'],m['down'])
                    active.setdefault(t,{})[token]=row
                active={t:s for t,s in active.items() if t>=at-src.BOOK_AGE_MS}
                stamps=[t for t,s in active.items() if len(s)==2 and t<=at]
                if not stamps or not op or op[2]>at or m['strike'] is None or abs(op[1]-m['strike'])>.01:
                    continue
                pair=[]
                for k in (m['up'],m['down']):
                    b=src.make_book(active[max(stamps)][k],m)
                    if not b['asks'] or not b['bids'] or not src.book_time_valid(b,at): break
                    bid=max(b['bids'],key=lambda p:float(p[0])); ask=min(b['asks'],key=lambda p:float(p[0]))
                    pair.append([float(bid[0]),float(bid[1]),float(ask[0]),float(ask[1]),b['min_size'],
                                 b['source_ms'],b['received_ms'],b['tick']])
                if len(pair)==2:
                    out.write(json.dumps(['q',slug,at,op[1],None,None,None,None,pair])+'\n')
                    n+=1
    frames.close()
    return quotes,spot,flags,dict(source='Outcometick',markets=len(markets),paired_frames=n,
        fee=0.07,official_offline=True,source_files={p.name:hashlib.sha256(p.read_bytes()).hexdigest()
                                                    for p in (marketfile,bookfile,spotfile,targetfile)})


def attribution(rows,events):
    winners={m['slug']:val for _,m,_,left,val,_,_ in events if left is None}
    per_market=Counter(); actions=defaultdict(lambda:Counter()); settlement_only=0; matched=0
    for r in rows:
        slug=r['slug']; per_market[slug]+=(r['pnl'] or 0)/1e6
        bucket=actions[r['action']]; bucket['operations']+=1;bucket['realized']+=(r['pnl'] or 0)/1e6
        if r['action']=='BUY' and slug in winners:
            gross=r['qty'] if winners[slug]==r['side'] else (r['qty']//2 if winners[slug]=='Void' else 0)
            settlement_only+=(gross-r['gross']-r['fee'])/1e6; matched+=1
    best=per_market.most_common(1)
    return dict(actions=actions,won=sum(v>0 for v in per_market.values()),lost=sum(v<0 for v in per_market.values()),
       best=best,realized_ex_best=sum(per_market.values())-sum(v for _,v in best),hold_identical_entries=settlement_only,
       comparable_entries=matched,actual_minus_hold=sum(v for slug,v in per_market.items() if slug in winners)-settlement_only)


def run(name,quote_root,output=None):
    out=output or HERE/name; out.mkdir(exist_ok=True)
    integrity=json.loads((HERE/'frozen.json').read_bytes())
    assert integrity['replay_sha256']==hashlib.sha256((HERE/'replay.py').read_bytes()).hexdigest() and integrity['rule']=='L1'
    if name=='oct18':
        quotes,spot,flags,meta=oct18_archive(out)
        days=['2026-10-18']; fee=.07
    else:
        quotes,spot,flags=(quote_root / n for n in ('direction-input.jsonl.gz','spot.csv.gz','snapshot-ms.csv.gz'))
        markets,_=data.load_events(quotes)
        days=sorted({datetime.fromtimestamp(m['start'],timezone.utc).date().isoformat() for m in markets.values()})
        fee_set=set()
        files=[OCT/d/'official.json' for d in days] if name=='oct36' else [quote_root/'official.json']
        matched=set()
        for file in files:
            for slug,row in json.loads(file.read_bytes()).items():
                assert row['fees_enabled'] and row['fees']['exponent']==1 and row['fees']['takerOnly']
                m=markets.get(slug)
                if m:
                    assert row['sides']==['Up','Down'] and (m['up'],m['down'])==tuple(row['tokens'])
                    assert row['condition']==m['condition']
                    matched.add(slug); fee_set.add(row['fees']['rate'])
        assert matched==set(markets)
        assert len(fee_set)==1
        fee=fee_set.pop();meta={'fee':fee,'source':'Pendulumflow','markets':len(markets)}
    with ThreadPoolExecutor(4) as pool: archives=list(pool.map(binance,days))
    with gzip.open(out/'binance.csv.gz','wt',newline='') as f:
        w=csv.writer(f)
        for _,records,_ in archives:w.writerows(records)
    # UTC dates of market opens, not settlement time, define the capture.
    fixed.BOOKS, fixed.SPOT, fixed.FLAGS = quotes,spot,flags
    fixed.HERE=out; fixed.local_time=lambda at: datetime.fromtimestamp(at/1000,timezone.utc).strftime('%Y-%m-%d %H:%M')
    fixed.WINDOWS['test']=(days[0],days[-1]); data.FEE_RATE=fee
    events,_=fixed.prepare('test')
    outrows=[]
    for control in (False,True):
        for scenario in fixed.SCENARIOS:
            result,rows=fixed.simulate(events,'L1',scenario,control)
            result.update(attribution(rows,events))
            assert all(r['gross']+r['fee']<=10000000 for r in rows if r['action']=='BUY')
            if rows:
                with (out/f"{'control' if control else 'lead'}-{scenario}-fills.csv").open('w',newline='') as f:
                    w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
            outrows.append(result)
    separate_hours=[]
    resolved={e[1]['slug'] for e in events if e[3] is None}
    if name=='octfull':
        remaining=[e for e in events if datetime.fromtimestamp(e[1]['start'],timezone.utc).hour!=12]
        for scenario in fixed.SCENARIOS:
            result,rows=fixed.simulate(remaining,'L1',scenario)
            separate_hours.append({**result,**attribution(rows,remaining)})
    outdata=dict(frozen=integrity,metadata=meta,days_utc=days,binance_sources={d:sha for d,_,sha in archives},
          records=len(events),book_frames=sum(e[3] is not None for e in events),
          model_frames=sum(e[3] is not None and 'p_up'in e[4] for e in events),results=outrows,
          markets_with_model=len({e[1]['slug'] for e in events if e[3] is not None and 'p_up' in e[4]}),
          markets_with_official=len(resolved),other_69_hour_results=separate_hours,
          inputs={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (quotes,spot,flags)})
    (out/'results.json').write_text(json.dumps(outdata,indent=2,ensure_ascii=False)+'\n')
    for r in outrows:print(name,r['control'],r['scenario'],r['entries'],r['realized'],r['realized_ex_best'],flush=True)


if __name__=='__main__':
    cli=argparse.ArgumentParser(); cli.add_argument('window',choices=('oct18','oct36','octfull'))
    cli.add_argument('--quote-root',type=Path,default=OCT)
    args=cli.parse_args(); run(args.window,args.quote_root)
