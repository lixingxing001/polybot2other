"""Read both venue L2 message types in receive order; use actual Up asset only."""
from collections import defaultdict
import csv
from datetime import datetime,timezone
import gzip
import json
import re
from fixing import quotes, prepare_daily, UNIT
from fix_inputs import ROOT

ARCH=ROOT/'data/backtest-cache/outcometick/polymarket-data-samples/data'
DATE='2026-10-18'
SLICE=re.compile(br'^\{"slug":"(btc-updown-5m-(\d+))",.*?"event_ts_ms":(\d+),"recv_ms":(\d+)')

def path(stem):return next(ARCH.rglob(stem))
def oracles(name):
    out={}
    with gzip.open(path(name),'rt') as f:
        for r in csv.DictReader(f):
            out.setdefault(int(r['feed_ts_ms'])//1000,(int(r['recv_ms'])*1000,float(r['value'])))
    return out


def external_day(high=False):
    spot=oracles('BTCUSD-prices-'+DATE+'.csv.gz');twap=oracles('BTCUSD-twap60s-prices-'+DATE+'.csv.gz')
    markets={};up={};strike_diff=[]
    for l in gzip.open(path('BTC-5m-markets-'+DATE+'.jsonl.gz')):
        m=json.loads(l);r=m['raw'];rid=m['slug'];start=m['start_sec']
        if not (datetime.fromtimestamp(start,timezone.utc).date().isoformat()==DATE and
                r.get('cryptoMarketConfig',{}).get('twapLookbackSeconds')==60 and
                'twap-60s' in r.get('resolutionSource','') and
                json.loads(r['outcomes'])==['Up','Down'] and r.get('feesEnabled') and
                r['feeSchedule']['exponent']==1):continue
        winner=None;at=None
        if m['resolved'] and m['outcome_prices'] in (['1','0'],['0','1']):
            winner='yes' if m['outcome_prices']==['1','0'] else 'no'
            at=round(max(datetime.fromisoformat(r[k]).timestamp() for k in ('updatedAt','closedTime'))*UNIT)
        conf={'fee':r['feeSchedule'],'condition':m['condition_id'],'tokens':json.dumps(m['token_ids']),
              'min':r['orderMinSize']}
        markets[rid]=(start,winner,at,conf);up[rid]=m['token_ids'][0]
        if start in twap and m.get('strike_value'):
            strike_diff.append(abs(twap[start][1]-int(m['strike_value'])/1e18))
    groups=defaultdict(list)
    for kind in ('book','price_change'):
        for line in gzip.open(path(f'BTC-5m-{kind}-{DATE}.jsonl.gz')):
            match=SLICE.match(line[:390])
            if not match:raise ValueError('source event schema changed')
            rid_b,start_b,src_b,rx_b=match.groups()
            src,rx=int(src_b)*1000,int(rx_b)*1000;start=int(start_b);end=(start+300)*UNIT
            if not end-45000000<=rx<end or src>=end:continue
            rid=rid_b.decode()
            if rid not in markets:continue
            r=json.loads(line);p=r['payload']
            if p['market']!=markets[rid][3]['condition']:continue
            if kind=='book':
                if r['asset_id']!=up[rid]:continue
                bp=[float(x['price']) for x in p['bids']];bq=[float(x['size']) for x in p['bids']]
                ap=[float(x['price']) for x in p['asks']];aq=[float(x['size']) for x in p['asks']]
                groups[rid].append((src,rx,'book',bp,bq,ap,aq,None,None,None,None,None))
            else:
                for x in p['price_changes']:
                    if x['asset_id']!=up[rid]:continue
                    groups[rid].append((src,rx,'price_change',None,None,None,None,x['side'],
                                        float(x['price']),float(x['size']),float(x['best_bid']),float(x['best_ask'])))
    bs=((rid,quotes(sorted(rows,key=lambda r:(r[1],r[0],r[2]!='book')),(markets[rid][0]+300)*UNIT))
        for rid,rows in groups.items())
    # October does not include tick-change messages. The first actually quoted
    # sub-cent level establishes the finer grid; until then assume one cent.
    grids=defaultdict(list)
    if high:
        for rid,rows in groups.items():
            for row in sorted(rows,key=lambda r:r[1]):
                prices=(row[3]+row[5]) if row[2]=='book' else [row[8]]
                if any(abs(p*100-round(p*100))>1e-6 for p in prices):
                    grids[rid]=[(row[1],.001)]
                    break
    result,counts=prepare_daily(DATE,markets,bs,spot,twap,high,grids)
    counts['strike_checked']=len(strike_diff);counts['max_strike_price_difference']=max(strike_diff,default=None)
    return result,counts
