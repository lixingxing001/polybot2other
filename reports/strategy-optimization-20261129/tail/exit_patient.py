"""Fixed take-principal exit on the historical patient-entry TAIL paper account."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, ROUND_CEILING
import gzip
import json
from pathlib import Path
import subprocess
import tempfile
from urllib.parse import urlencode

import patient
from polybot2other.tail_patient import CENT, FEE_RATE_CEILING, plan_patient_order, trade_through, validate_tape

HERE=Path(__file__).resolve().parent
DIR=HERE.parents[2]/'data/backtest-cache/optimization-20261129/tail-exit'
D=Decimal


def buys_for(row, frozen):
    DIR.mkdir(parents=True,exist_ok=True)
    path=DIR/(row['slug']+'.json')
    start,end=row['cut']+120,min(row['closed'],row['cut']+86400)
    if row['slug'] not in frozen and not path.exists():
        params=dict(condition=row['condition'],side='BUY',taker_only='true',start=start,end=end,limit=500)
        cursors=set();trades={};lowest=float('inf');pages=0
        while True:
            url='https://data-api.polymarket.com/v2/trades?'+urlencode(params)
            page=json.loads(subprocess.check_output(['curl','-fsSL','--compressed','--max-time','30',
                                                     '--retry','3','--retry-all-errors',url]))
            pages+=1
            for t in page['data']:
                ts=int(t['timestamp'])
                if t['condition_id'].lower()!=row['condition'].lower() or t['side']!='BUY' or ts>lowest:
                    raise ValueError('Wrong market, taker side or sequence in buy tape for '+row['slug'])
                lowest=ts
                if t['token_id']==row['token'] and start<=ts<=end:
                    key=t['transaction_hash'],ts,str(t['price']),str(t['size']),t['token_id']
                    trades[key]=[ts,key[2],key[3]]
            more=page['pagination']['has_more']
            if type(more) is not bool:raise ValueError('Missing buy tape pagination status')
            if not more or lowest<start:break
            cur=page['pagination'].get('next_cursor')
            if not cur or cur in cursors or pages>=200:raise ValueError('Incomplete buy tape for '+row['slug'])
            cursors.add(cur);params['cursor']=cur
        data=dict(complete=True,condition=row['condition'],token=row['token'],side='BUY',taker_only=True,
                  start=start,end=end,pages=pages,trades=sorted(trades.values()))
        with tempfile.NamedTemporaryFile(mode='w',dir=DIR,delete=False) as f:
            json.dump(data,f);tmp=Path(f.name)
        tmp.replace(path)
    data=frozen[row['slug']] if row['slug'] in frozen else json.loads(path.read_text())
    if (data.get('complete') is not True or data.get('side')!='BUY' or data.get('taker_only') is not True
        or data['condition']!=row['condition'] or data['token']!=row['token'] or data['start']>start or data['end']<end):
        raise ValueError('Incomplete or mismatched buy tape for '+row['slug'])
    return data


def fill_times(trades,start,end,limit,requested,part,side):
    """Whole-share cumulative fills with distinct clocks and strict price-through evidence."""
    accrued=D(0);filled=0;events=[];count=0
    previous=0
    for stamp,px,sz in trades:
        if stamp<previous:raise ValueError('Unsorted tape')
        previous=stamp
        if not start<stamp<end:continue
        p,q=D(str(px)),D(str(sz))
        if not (p.is_finite() and q.is_finite() and 0<p<=1 and q>0):
            raise ValueError('Invalid trade print')
        if (p<limit if side=='SELL' else p>limit):
            count+=1;accrued+=q
            supported=min(requested,int(accrued*part))
            if supported>filled:
                events.append((stamp,supported-filled))
                filled=supported
            if filled==requested:break
    return events,count


def sale_price(order,tick):
    for cents in range(1,100):
        px=CENT*cents
        if px%tick:continue
        fee=FEE_RATE_CEILING*px*(1-px)
        if px-fee>=2*order.cost_per_share:
            return px,fee
    raise ValueError('No valid double-cost sell price')


def sale_size(held,unit,net_exit,minimum):
    # Register no order if the minimum tradable exit would exceed needed shares.
    required=int((held*unit/net_exit).to_integral_value(rounding=ROUND_CEILING))
    return required if minimum<=required<=held else 0


def boundary(held,requested,entry_cost,net_exit,minimum,pay):
    # The actual queue could give extra entries; for each possible whole-share
    # position, even zero supported exits is allowed in this deliberately wide bound.
    possible=[]
    for qty in range(held,requested+1):
        target=sale_size(qty,entry_cost,net_exit,minimum)
        hold=qty*(pay-entry_cost)
        possible.extend((hold,hold+target*(net_exit-pay)))
    return min(possible),max(possible)


def evaluate(row,entry,buys,participation):
    order=plan_patient_order(row['p'],entry)
    if order is None:return None
    enter=row['cut']+60
    cancel=row['cut']+8*3600
    end=min(row['closed'],row['cut']+86400)
    arrival=cancel
    entries,sells_seen=fill_times(entry['trades'],enter,cancel,order.price,order.quantity,participation,'SELL')
    held=sum(q for _,q in entries)
    matched,_=trade_through(order,entry,condition=row['condition'],token=row['token'],
                            entered=enter,expires=cancel,participation=participation)
    assert matched==held
    if held==order.quantity:arrival=entries[-1][0]
    minimum=D(str(entry['minimum']))
    limit,sell_fee=sale_price(order,D(str(entry['tick'])))
    exit_net=limit-sell_fee
    target=sale_size(held,order.cost_per_share,exit_net,minimum)
    exits=[];buy_prints=0;exit_at=arrival+60
    if target and exit_at<end:
        if buys is None:raise ValueError('Missing buy tape for '+row['slug'])
        exits,buy_prints=fill_times(buys['trades'],exit_at,end,limit,target,participation,'BUY')
    sold=sum(q for _,q in exits)
    assert 0<=sold<=target<=held<=order.quantity and all(exit_at<t<end for t,_ in exits)
    unit=order.cost_per_share;cost=unit*held;pay=D(row['pay']);revenue=exit_net*sold
    official=(held-sold)*pay
    hold=held*pay-cost;net=official+revenue-cost
    lower,upper=boundary(held,order.quantity,unit,exit_net,minimum,pay)
    fixed_possible=hold+target*(exit_net-pay)
    initial=unit*order.quantity
    cash=[(enter,1,-initial),(arrival,0,initial-cost),(row['closed'],0,official)]
    cash.extend((t,0,exit_net*q) for t,q in exits)
    return dict(date=row['date'],slug=row['slug'],entered=enter,entry_window_end=arrival,entry_requested=order.quantity,
                entry_limit=float(order.price),held=held,entry_prints=sells_seen,entry_fills=entries,
                entry_cost=float(cost),entry_fees=float(order.fee_per_share*held),exit_ready=exit_at,
                exit_deadline=end,exit_limit=float(limit),exit_requested=target,exit_prints=buy_prints,
                exit_fills=exits,sold=sold,principal_recouped=bool(held and revenue>=cost),
                exit_revenue=float(revenue),exit_fees=float(sell_fee*sold),residual=held-sold,
                payout=row['pay'],closed=row['closed'],official_redemption=float(official),
                hold_net=float(hold),net=float(net),lower=float(lower),upper=float(upper),
                closed_entry_exit_low=float(min(hold,fixed_possible)),closed_entry_exit_high=float(max(hold,fixed_possible))),cash


def run(inputs,part):
    events=[];records=[];rejected=[]
    for signal,ent,buys in inputs:
        trade=evaluate(signal,ent,buys,part)
        if trade is None:rejected.append(signal['slug']);continue
        r,moves=trade;records.append(r);events.extend(moves)
    cash=mincash=D(100)
    for _,_,amount in sorted(events):
        cash+=amount;mincash=min(mincash,cash)
    if mincash<0:raise ValueError('Insufficient chronological buying power')
    equity=peak=100.;dd=0.
    for r in sorted(records,key=lambda r:(r['closed'],r['slug'])):
        equity+=r['net'];peak=max(equity,peak);dd=max(dd,peak-equity)
    net=sum(r['net'] for r in records);assert abs(cash-D(str(100+net)))<D('.000001')
    winners=[r for r in records if r['net']>0];best=max(winners,key=lambda r:r['net']) if winners else None
    def total(key):return round(sum(r[key] for r in records),5)
    return dict(signals=len(inputs),orders=len(records),metadata_rejected=rejected,
                entries=sum(r['held']>0 for r in records),exit_requests=sum(r['exit_requested']>0 for r in records),
                exit_fills=sum(r['sold']>0 for r in records),principal_recouped=sum(r['principal_recouped'] for r in records),
                winning_markets=len(winners),entry_fees=total('entry_fees'),exit_fees=total('exit_fees'),
                cash=float(cash),min_cash=float(mincash),total_net=round(net,5),hold_net=total('hold_net'),
                exit_increment=round(net-total('hold_net'),5),settled_drawdown=round(dd,5),
                largest_win=({k:best[k] for k in ('date','slug','net')} if best else None),
                net_without_largest_win=round(net-(best['net'] if best else 0),5),
                two_leg_lower=total('lower'),two_leg_upper=total('upper'),
                fixed_entry_exit_low=total('closed_entry_exit_low'),fixed_entry_exit_high=total('closed_entry_exit_high'),
                records=records)


def tapes(row,entries,buys):
    if row['slug'] in entries:
        entry=entries[row['slug']]
    else:
        patient.fetch_signal(row)
        entry=json.loads((patient.CACHE/(row['slug']+'.json')).read_text())
    validate_tape(entry,row['condition'],row['token'])
    order=plan_patient_order(row['p'],entry)
    if order is not None:
        n,_=trade_through(order,entry,condition=row['condition'],token=row['token'],entered=row['cut']+60,
                          expires=row['cut']+8*3600)
        if n:return row,entry,buys_for(row,buys)
    return row,entry,None


def main():
    p=argparse.ArgumentParser()
    p.add_argument('stage',choices=('train','test','spring','winter','all'));p.add_argument('--winter',type=Path,default=HERE/'winter-input.json.gz')
    p.add_argument('--output-tag',choices=['fine'])
    a=p.parse_args()
    if a.output_tag and a.stage not in ('winter','all'):p.error('The fine-grid input tag applies to winter or all only')
    sources=[patient.BASE] if a.stage in ('train','test') else [HERE/'tail-extended.json.gz'] if a.stage=='spring' else [a.winter]
    if a.stage=='all':sources=[a.winter,HERE/'tail-extended.json.gz',patient.BASE]
    signals=sorted((r for file in sources for r in patient.reference_signals(file)),key=lambda r:r['cut'])
    if a.stage=='train':signals=[r for r in signals if '2026-06'<=r['date']<'2026-10']
    if a.stage=='test':signals=[r for r in signals if r['date']>='2026-10']
    if len(set(r['date'] for r in signals))!=len(signals):raise ValueError('Repeated date')
    archive=HERE/('exit-tapes-fine.json.gz' if a.output_tag else 'exit-tapes.json.gz')
    baseline_archive=HERE/'exit-tapes.json.gz'
    frozen=json.load(gzip.open(archive)) if archive.exists() else {'entries':{},'buys':{}}
    if a.output_tag and baseline_archive.exists():
        baseline=json.load(gzip.open(baseline_archive))
        for k in ('entries','buys'):
            frozen[k]={**baseline[k],**frozen[k]}
    for source in sources:
        with gzip.open(source) as f:
            frozen['entries'].update(json.load(f).get('tapes',{}))
    with ThreadPoolExecutor(6) as pool:
        inputs=list(pool.map(lambda r:tapes(r,frozen['entries'],frozen['buys']),signals))
    if a.stage=='all' or a.output_tag:
        locked={'entries':{r['slug']:entry for r,entry,_ in inputs},
                'buys':{r['slug']:buy for r,_,buy in inputs if buy is not None}}
        if a.output_tag and a.stage!='all':
            locked={k:{**frozen[k],**locked[k]} for k in ('entries','buys')}
        with gzip.GzipFile(filename=str(archive),mode='wb',mtime=0) as f:
            f.write(json.dumps(locked,separators=(',',':'),sort_keys=True).encode())
    res={k:run(inputs,part) for k,part in (('base',D(1)),('stress',D('.25')))}
    tag='-'+a.output_tag if a.output_tag else ''
    (HERE/f'exit-{a.stage}{tag}.json').write_text(json.dumps(res,indent=2)+'\n')
    print(a.stage,{k:{kk:v[kk] for kk in ('entries','exit_fills','principal_recouped','total_net','hold_net','settled_drawdown','net_without_largest_win')} for k,v in res.items()})

if __name__=='__main__':main()
