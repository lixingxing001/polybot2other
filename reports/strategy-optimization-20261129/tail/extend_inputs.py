"""Archive April/May daily BTC Above markets using the original TAIL decision clock."""
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from datetime import date,datetime,timedelta,timezone
import gzip
import json
from pathlib import Path
import re
import subprocess
from urllib.parse import urlencode

HERE=Path(__file__).resolve().parent
CACHE=HERE.parents[2]/'data/backtest-cache/optimization-20261129/tail'
CACHE.mkdir(parents=True,exist_ok=True)
START=date(2026,4,1)
END=date(2026,6,1)
DAYS=[START+timedelta(days=i) for i in range((END-START).days)]

def unix(s):return int(datetime.fromisoformat(s.replace('Z','+00:00')).timestamp())

def get(key,url):
    dest=CACHE/(key+'.json')
    if dest.exists():return json.loads(dest.read_bytes())
    body=subprocess.check_output(['curl','-fsSL','--compressed','--max-time','25','--retry','3','--retry-all-errors',url],stderr=subprocess.PIPE)
    obj=json.loads(body)
    tmp=dest.with_suffix('.tmp');tmp.write_bytes(body);tmp.replace(dest)
    return obj


def markets(d):
    slug='bitcoin-above-on-'+d.strftime('%B').lower()+'-'+str(d.day)
    if d>=date(2026,5,22):
        slug+='-2026'
    e=get(slug,'https://gamma-api.polymarket.com/events/slug/'+slug)
    cutoff=unix(e['endDate'])-86400
    assert datetime.fromtimestamp(cutoff+86400,timezone.utc).date()==d
    rows=[]
    for m in e['markets']:
        if not re.search(r'bitcoin be above',m['question'],re.I):continue
        desc=m['description'].lower()
        if not all(k in desc for k in ('binance','btc/usdt','1 minute','12:00','close')):continue
        if not m.get('acceptingOrdersTimestamp') or unix(m['endDate'])!=cutoff+86400:continue
        opened=unix(m['acceptingOrdersTimestamp'])
        closed=unix(m['closedTime']) if m.get('closedTime') else None
        if not opened<=cutoff or (closed and closed<=cutoff):continue
        i=json.loads(m['outcomes']).index('No');tokens=json.loads(m['clobTokenIds']);out=json.loads(m['outcomePrices'])[i]
        pay=int(out) if (m.get('umaResolutionStatus','').lower()=='resolved' and m.get('closed') and out in ('0','1')) else None
        rows.append(dict(family='daily',date=d.isoformat(),event=slug,slug=m['slug'],token=tokens[i],cut=cutoff,
                         strike=int(re.search(r'\$([\d,]+)',m['question']).group(1).replace(',','')),
                         pay=pay,opened=opened,closed=closed,condition=m['conditionId']))
    return rows


def quote(m):
    t=m['cut']-1
    for _ in range(3):
        params=urlencode({'token_id':m['token'],'as_of':t})
        p=get(f"p-{t}-{m['token']}",'https://data-api.polymarket.com/v2/prices-history?'+params)['data']
        if not p:return dict(m,report='no_price')
        row=max(p,key=lambda k:k['timestamp']);s=row['timestamp'];w=row['resolution_seconds']
        if s+w<=m['cut']:
            if m['cut']-s>14400:return dict(m,report='stale')
            return dict(m,report='usable',p=row['price'],qts=s,width=w)
        t=s-1
    raise ValueError('unavailable completed bucket')

def main():
    with ThreadPoolExecutor(12) as ex:
        all_days=list(ex.map(markets,DAYS))
        rows=[m for ms in all_days for m in ms]
        print('discovered',len(rows),'across',sum(bool(ms) for ms in all_days),'dates',flush=True)
        futures=[(r,ex.submit(quote,r)) for r in rows]
        prices=[];errors=[]
        for idx,(r,f) in enumerate(futures):
            try:prices.append(f.result())
            except Exception as e:
                errors.append([r['slug'],str(e)]);prices.append(dict(r,report='request_error'))
            if (idx+1)%100==0:print('prices',idx+1,'/',len(rows),flush=True)
    used_hours=sorted({datetime.fromtimestamp(r['cut'],timezone.utc).hour for r in rows})
    bars={}
    for h in used_hours:
        q=dict(symbol='BTCUSDT',interval='1d',timeZone=str(24-h),startTime=unix('2025-03-20T00:00:00Z')*1000,
               endTime=unix('2026-06-01T23:00:00Z')*1000,limit=1000)
        bars[str(h)]=[[r[0],r[4],r[6]] for r in get(f'btc-april-may-{h}','https://data-api.binance.vision/api/v3/klines?'+urlencode(q))]
    prices.sort(key=lambda r:(r['cut'],r['slug']))
    with gzip.GzipFile(filename=str(HERE/'tail-extended.json.gz'),mode='wb',mtime=0) as f:
        f.write(json.dumps(dict(bars=bars,quotes=prices),separators=(',',':')).encode())
    md=dict(date_first=DAYS[0].isoformat(),date_last=DAYS[-1].isoformat(),dates=len(DAYS),days_with_market=sum(bool(x) for x in all_days),
            markets=len(prices),states=dict(Counter(r['report'] for r in prices)),official=sum(r['pay'] is not None for r in prices),errors=errors,
            missing_dates=[d.isoformat() for d,ms in zip(DAYS,all_days) if not ms],bar_counts={k:len(v) for k,v in bars.items()})
    (HERE/'tail-extended-coverage.json').write_text(json.dumps(md,indent=2)+'\n')
    print(md,flush=True)
if __name__=='__main__':main()
