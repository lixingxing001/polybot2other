"""Audit the frozen quote at every UTC hour boundary using PM HftBacktest.

Native fills are an additional constraint only; the normalized second leg can
never create a fill without its original independent same-token print.
"""
import argparse
import json
import subprocess
import sys
import tempfile
from collections import Counter
from importlib.metadata import version
from pathlib import Path

import numpy as np
import polars as pl
from hftbacktest import BacktestAssetPoly, GTX, LIMIT, ROIVectorMarketDepthBacktest, polymarket_to_hbt
from numba import njit

HERE=Path(__file__).parent
SECOND=1_000_000_000


@njit
def replay_orders(hbt,when,price,shares,cancel_request,latency):
    if hbt.elapse(1)!=0 or hbt.current_timestamp>when:
        return -1,0.,0.
    if hbt.elapse(when-hbt.current_timestamp)!=0:
        return -1,0.,0.
    hbt.submit_sell_order(0,1,price,shares,GTX,LIMIT,False)
    hbt.submit_buy_order(0,2,1.-price,shares,GTX,LIMIT,False)
    rc=hbt.elapse(cancel_request-hbt.current_timestamp)
    if rc!=0:
        return -rc,0.,0.
    for oid in (1,2):
        order=hbt.orders(0).get(oid)
        if order is not None and order.cancellable:
            hbt.cancel(0,oid,False)
    rc=hbt.elapse(2*latency+SECOND)
    if rc!=0:
        return -rc,0.,0.
    fills=np.zeros(2)
    for k in (0,1):
        order=hbt.orders(0).get(k+1)
        if order is not None:
            fills[k]=max(0.,order.qty-order.leaves_qty) if order.status in (3,4,5) else 0.
    return 0,fills[0],fills[1]


def run(root,source,scope):
    days=sorted(set(r['day_utc'] for account in source['selected'] for r in account['rows']))
    info={'framework':version('pm-hftbacktest'),'sampling':scope,'groups':[]}
    totals=[Counter(),Counter()]
    detail=[[],[]]
    for day in days:
        rows=[{r['slug']:r for r in a['rows'] if r['day_utc']==day and
               (scope=='all' or int(r['slug'].rsplit('-',1)[1])%3600==0)} for a in source['selected']]
        slugs=set(rows[0])|set(rows[1])
        base=pl.col('market_slug').str.split('-').list.last().cast(pl.Int64)*SECOND
        window=(pl.col('local_timestamp').dt.epoch('ns')<base+15*SECOND)&(pl.col('timestamp').dt.epoch('ns')<base+15*SECOND)
        l2=(pl.scan_parquet(root/'l2'/f'date={day}'/'part-0.parquet').filter(pl.col('market_slug').is_in(list(slugs)) & window &
              pl.col('event_type').is_in(['book','price_change'])).collect().partition_by('market_slug',as_dict=True))
        tape=(pl.read_parquet(root/'trades'/f'date={day}'/'part-0.parquet').filter(
             pl.col('market_slug').is_in(list(slugs)) & window).partition_by('market_slug',as_dict=True))
        for slug in sorted(slugs):
            key=(slug,)
            if key not in tape or key not in l2:
                for n in (0,1):
                    if slug in rows[n]:totals[n]['missing_market_data']+=1
                continue
            events=polymarket_to_hbt(l2[key],trade_df=tape[key])
            start=int(slug.rsplit('-',1)[1])*SECOND
            for n,account in enumerate(source['selected']):
                if slug not in rows[n]: continue
                row=rows[n][slug]
                price=account['rule']['limit']/1000
                latency=(3 if n else 1)*SECOND
                cancel_at=start+(account['rule']['cancel_offset']+(2 if n else 0))*SECOND
                asset=(BacktestAssetPoly().data(events).risk_adverse_queue_model().partial_fill_exchange()
                      .constant_order_latency(latency,latency).binary_fee_model(maker_fee_rate=0.,taker_fee_rate=0.))
                hbt=ROIVectorMarketDepthBacktest([asset])
                try:
                    status,nu,nd=replay_orders(hbt,row['opened_us']*1000,price,9.99,cancel_at-latency,latency)
                finally:
                    hbt.close()
                tally=totals[n]
                tally['sampled']+=1
                if status!=0:
                    tally['framework_error']+=1
                    detail[n].append({'slug':slug,'engine_status':status})
                    continue
                tally['valid']+=1
                u,d=min(row['sold_up'],nu),min(row['sold_down'],nd)
                tally['legs_with_direct_evidence']+=(row['sold_up']>0)+(row['sold_down']>0)
                tally['direct_shares']+=row['sold_up']+row['sold_down']
                tally['intersection_shares']+=u+d
                tally['legs_with_exact_quantity_match']+=int(u==row['sold_up'] and u>0)+int(d==row['sold_down'] and d>0)
                proceeds=(u+d)*(price-(.01 if n else 0))
                lo=proceeds+9.99-max(u,d)-10
                hi=proceeds+9.99-min(u,d)-10
                if row.get('winner') in ('yes','no'):
                    lo=hi=proceeds+9.99-(u if row['winner']=='yes' else d)-10
                tally['terminal_low']+=lo
                tally['terminal_high']+=hi
                detail[n].append({'slug':slug,'native':[nu,nd],'same_token':[row['sold_up'],row['sold_down']],
                                  'intersection':[u,d],'net_bounds':[round(lo,6),round(hi,6)]})
        print(day,'done',flush=True)
    for n in (0,1):
        info['groups'].append({'stress':bool(n),'totals':{k:round(v,6) for k,v in totals[n].items()},
                               'rows':detail[n]})
    return info


def isolated(root, ledger, scope):
    """Isolate the Rust extension per group; preserve failing cases in the output."""
    out=dict(framework=version('pm-hftbacktest'),sampling=scope,groups=[])
    sample=sorted({r['slug'] for a in ledger['selected'] for r in a['rows']
                   if scope=='all' or int(r['slug'].rsplit('-',1)[1])%3600==0})
    groups=[{'stress':bool(n),'totals':Counter(),'rows':[]} for n in (0,1)]
    with tempfile.TemporaryDirectory() as tmp:
        inp=Path(tmp)/'chunk.json'
        dest=Path(tmp)/'result.json'
        def batch(slugs):
            subset={'selected':[dict(a,rows=[r for r in a['rows'] if r['slug'] in slugs]) for a in ledger['selected']]}
            inp.write_text(json.dumps(subset))
            result=subprocess.run([sys.executable,__file__,str(root),'--input',str(inp),'--output',str(dest),'--scope',scope],
                                  stdout=subprocess.DEVNULL)
            if result.returncode==0:
                parts=json.loads(dest.read_text())['groups']
                for group,part in zip(groups,parts):
                    group['totals'].update(part['totals'])
                    group['rows'].extend(part['rows'])
                return
            if len(slugs)>1:
                half=len(slugs)//2
                batch(slugs[:half])
                batch(slugs[half:])
                return
            for group,a in zip(groups,subset['selected']):
                if a['rows']:
                    group['totals'].update(sampled=1,framework_error=1)
                    group['rows'].append(dict(slug=slugs[0],process_exit_status=result.returncode))
        for i in range(0,len(sample),24):
            batch(sample[i:i+24])
            print('Audited',min(i+24,len(sample)),'of',len(sample),flush=True)
    for group in groups:
        group['totals']={k:round(v,6) for k,v in group['totals'].items()}
    out['groups']=groups
    return out


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('root',type=Path)
    p.add_argument('--scope',choices=('hourly','all'),default='hourly')
    p.add_argument('--confirmed',action='store_true',help='Use historical Polygon-confirmed settlement cash flow')
    p.add_argument('--input',type=Path)
    p.add_argument('--output',type=Path)
    args=p.parse_args()
    if args.input:
        out=run(args.root,json.loads(args.input.read_text()),args.scope)
        dest=args.output
    elif args.confirmed:
        ledger={'selected':json.loads((HERE/'confirmed-replay.json').read_text())['single_test']}
        dest=HERE/f'native-confirmed-{args.scope}.json'
        out=isolated(args.root,ledger,args.scope)
    else:
        ledger=json.loads((HERE/'heldout.json').read_text())
        dest=HERE/f'native-{args.scope}.json'
        out=run(args.root,ledger,args.scope)
    dest.write_text(json.dumps(out,indent=2)+'\n')
    print([g['totals'] for g in out['groups']])
