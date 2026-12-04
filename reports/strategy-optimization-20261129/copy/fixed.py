"""Frozen Tsamam public-source, fixed-size paper limit-order study."""
import argparse
from collections import Counter,defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone
from decimal import Decimal,ROUND_CEILING,ROUND_FLOOR,ROUND_HALF_UP
import gzip
import hashlib
import json
from pathlib import Path
import subprocess
from urllib.parse import urlencode

HERE=Path(__file__).resolve().parent
SOURCE=HERE.parents[1]/'strategy-backtest-20261128/copy/public-activity.json.gz'
CACHE=HERE.parents[2]/'data/backtest-cache/optimization-20261129/copy-fixed'
D=Decimal
CENT=D('.01')
CUT=int(datetime(2026,11,15,tzinfo=timezone.utc).timestamp())


def stamp(s):
    return int(datetime.fromisoformat(s.replace('Z','+00:00')).timestamp()) if s else None


def read(key,url):
    CACHE.mkdir(parents=True,exist_ok=True)
    p=CACHE/(key+'.json')
    if not p.exists():
        raw=subprocess.check_output(['curl','-fsSL','--compressed','--max-time','30','--retry','3','--retry-all-errors',url])
        json.loads(raw)
        tmp=p.with_suffix('.tmp');tmp.write_bytes(raw);tmp.replace(p)
    return json.loads(p.read_bytes())


def source_orders(rows):
    seq=sorted(rows,key=lambda r:r['timestamp'])
    buys=[r for r in seq if r['side']=='BUY']
    if not buys:return None,None,'no_public_buy'
    t=buys[0]['timestamp'];first=[r for r in buys if r['timestamp']==t]
    if len({r['token_id'] for r in first})!=1:return None,None,'ambiguous_first_direction'
    b=min(first,key=lambda r:D(str(r['price'])))
    sells=[r for r in seq if r['token_id']==b['token_id'] and r['side']=='SELL' and r['timestamp']>=t]
    if sells and sells[0]['timestamp']==t:return None,None,'same_second_buy_and_sell'
    s=(max((r for r in sells if r['timestamp']==sells[0]['timestamp']),key=lambda r:D(str(r['price']))) if sells else None)
    return b,s,''


def prints(condition,token,side,lo,hi,excluded,wallet):
    if lo>=hi:return [],0,0
    params=dict(condition=condition,side=side,taker_only='true',start=lo,end=hi,limit=500)
    seen=set();floor=float('inf');pages=0;keepers={};excluded_count=0
    while True:
        u='https://data-api.polymarket.com/v2/trades?'+urlencode(params)
        blob=read(hashlib.sha256(u.encode()).hexdigest(),u);pages+=1
        for t in blob['data']:
            ts=t['timestamp']
            if ts>floor or t['condition_id'].lower()!=condition.lower() or t['side']!=side:
                raise ValueError('Invalid activity sequence, token or taker side')
            floor=ts
            if t['token_id']!=token or not lo<ts<hi:continue
            if t['transaction_hash'].lower() in excluded or t['proxy_wallet'].lower()==wallet:
                excluded_count+=1;continue
            k=(t['transaction_hash'].lower(),ts,str(t['price']),str(t['size']),t['token_id'],t['proxy_wallet'].lower())
            keepers[k]=[ts,k[2],k[3],k[0],k[5],token,side]
        more=blob['pagination'].get('has_more')
        if type(more) is not bool:raise ValueError('Unverified pagination')
        if not more or floor<lo:break
        c=blob['pagination'].get('next_cursor')
        if not c or c in seen or pages>=200:raise ValueError('Incomplete copy tape')
        seen.add(c);params['cursor']=c
    return sorted(keepers.values()),pages,excluded_count


def capture(group,end,wallet):
    sample=group[0];slug=sample['slug'];c=sample['condition_id']
    raw=read('market-'+slug,'https://gamma-api.polymarket.com/markets/slug/'+slug)
    if raw['slug']!=slug or raw['conditionId'].lower()!=c.lower():raise ValueError('Unexpected market identity')
    tokens=json.loads(raw['clobTokenIds']);outcomes=json.loads(raw['outcomes'])
    for r in group:
        if r['condition_id']!=c or outcomes[tokens.index(r['token_id'])]!=r['outcome']:
            raise ValueError('Unexpected outcome or target token')
    token=sample['token_id'];idx=tokens.index(token)
    close=stamp(raw.get('closedTime'));updated=stamp(raw.get('updatedAt'));cutoff=stamp(raw.get('endDate'))
    opened=stamp(raw.get('acceptingOrdersTimestamp'))
    if cutoff is None:raise ValueError('No market cutoff')
    market_end=min(v for v in (end,close,cutoff) if v is not None)
    payout=None;resolution=None
    if raw.get('closed') is True and raw.get('umaResolutionStatus')=='resolved' and close and updated:
        at=max(close,updated)
        prices=json.loads(raw['outcomePrices'])
        if at<=end and prices[idx] in ('0','1'):
            resolution=at;payout=int(prices[idx])
    b,s,why=source_orders(group)
    info=dict(slug=slug,condition=c,token=token,opened=opened,end=market_end,venue_end=cutoff,
              official_resolution=resolution,official_payout=payout,minimum=raw.get('orderMinSize'),
              tick=raw.get('orderPriceMinTickSize'),fee=raw.get('feeSchedule'),fees_enabled=raw.get('feesEnabled'),
              source_count=len(group),source_buy=None if not b else [b['timestamp'],str(b['price'])],
              source_sell=None if not s else [s['timestamp'],str(s['price'])],skipped=why,
              entry_prints=[],exit_prints=[],pages=0,excluded=0,complete=True)
    if not b:return info
    hashed={r['transaction_hash'].lower() for r in group}
    for leg,signal,side in (('entry_prints',b,'SELL'),('exit_prints',s,'BUY')):
        if not signal:continue
        lo=signal['timestamp']+6;hi=min(lo+900,market_end)
        if leg=='entry_prints' and s:hi=min(hi,s['timestamp']+6)
        trades,pages,omitted=prints(c,b['token_id'],side,lo,hi,hashed,wallet)
        info[leg]=trades;info['pages']+=pages;info['excluded']+=omitted
    return info


def freeze():
    public=json.load(gzip.open(SOURCE))
    groups=defaultdict(list)
    for row in public['rows']:groups[row['condition_id']].append(row)
    with ThreadPoolExecutor(8) as ex:
        items=list(ex.map(lambda g:capture(g,public['end'],public['wallet'].lower()),groups.values()))
    out=dict(start=public['start'],end=public['end'],wallet=public['wallet'],wallet_activities=len(public['rows']),markets=items)
    with gzip.GzipFile(filename=str(HERE/'fixed-input.json.gz'),mode='wb',mtime=0) as f:
        f.write(json.dumps(out,separators=(',',':'),sort_keys=True).encode())
    print('frozen',len(items),'markets',sum(m['pages'] for m in items),'pages',flush=True)
    return out


def rounded_fee(price,quantity,rate,exponent):
    return (quantity*rate*(price*(1-price))**exponent).quantize(D('.00001'),rounding=ROUND_HALF_UP)


def price_limit(quoted,tick,buy):
    rounding=ROUND_FLOOR if buy else ROUND_CEILING
    cents=D(str(quoted)).quantize(CENT,rounding=rounding)
    return (cents/tick).to_integral_value(rounding=rounding)*tick


def collect_events(markets,part):
    """Produce pre-decision orders and independently timed through-price evidence."""
    events=[];records={}
    for m in markets:
        slug=m['slug'];bid=m['source_buy'];ask=m['source_sell']
        r=records[slug]=dict(source_buy=bid,source_sell=ask,skip=m['skipped'],bought=0,sold=0,redeemed=0,
                             fee=D(0),buy_cost=D(0),proceeds=D(0),basis=D(0),quantity=0,
                             reserved=D(0),realized=D(0),executions=[])
        if r['skip']:continue
        if not m['minimum'] or not m['tick'] or not m['opened'] or type(m['fees_enabled']) is not bool:
            r['skip']='missing_market_terms';continue
        tick=D(str(m['tick']));minimum=D(str(m['minimum']))
        schedule=m['fee'] if m['fees_enabled'] else {'rate':0,'exponent':1}
        if not schedule or schedule.get('rate') is None or schedule.get('exponent') not in (1,2):
            r['skip']='unverified_fees';continue
        rate=D(str(schedule['rate']));exponent=int(schedule['exponent'])
        if tick<=0 or minimum<=0 or not 0<=rate<=1:r['skip']='invalid_market_terms';continue
        p=price_limit(bid[1],tick,True);start=bid[0]+6
        if not 0<p<1:r['skip']='no_valid_buy_limit';continue
        if not m['opened']<=start<m['end']:r['skip']='entry_outside_market';continue
        qty=max(5,int(minimum.to_integral_value(rounding=ROUND_CEILING)),int((1/p).to_integral_value(rounding=ROUND_CEILING)))
        fee_ceiling=(rate*(p*(1-p))**exponent).quantize(D('.00001'),rounding=ROUND_CEILING)
        reserve=qty*(p+fee_ceiling)
        if reserve>5:r['skip']='minimum_exceeds_cap';continue
        working_end=min(start+900,m['end'],ask[0]+6 if ask else m['end'])
        r.update(wanted=qty,buy_limit=p,rate=rate,exponent=exponent,minimum=minimum,
                 requested_reserve=reserve,entry_start=start,entry_end=working_end)
        events.extend(((start,2,slug,'open_buy',None),(working_end,0,slug,'close_buy',None)))
        if m['official_resolution'] is not None:
            events.append((m['official_resolution'],1,slug,'settle',m['official_payout']))
        for leg,source_time,prints,buy in (('buy',start,m['entry_prints'],True),
                                           ('sell',ask[0]+6 if ask else 0,m['exit_prints'],False)):
            if not buy and not ask:continue
            limit=p if buy else price_limit(ask[1],tick,False)
            stop=working_end if buy else min(source_time+900,m['end'])
            if source_time>=stop or not 0<limit<1:continue
            if not buy:
                r.update(sell_limit=limit,exit_start=source_time,exit_end=stop)
                events.append((source_time,3,slug,'open_sell',None))
            volume=D(0);recognized=0
            for ts,price,size,*_proof in prints:
                px,sz=D(price),D(size)
                if not (0<px<=1 and sz>0):raise ValueError('Invalid market trade')
                if source_time<ts<stop and (px<limit if buy else px>limit):
                    volume+=sz
                    supported=int(volume*part)
                    if supported>recognized:
                        events.append((ts,4,slug,'fill_'+leg,supported-recognized))
                        recognized=supported
    return sorted(events),records


def replay(public,part):
    events,positions=collect_events(public['markets'],part)
    cash=min_cash=D(100)
    snapshots={};peak=D(0);drawdown=D(0);realized=D(0)
    def equity():
        basis=sum(r['basis'] for r in positions.values());held=sum(r['reserved'] for r in positions.values())
        return {'cash':cash,'open_cost':basis,'reserved':held,'equity_at_cost':cash+basis+held,
                'equity_at_zero_payout':cash+held,'realized':realized}
    for at,priority,slug,kind,info in events:
        if at>CUT and 'pre_cut' not in snapshots:snapshots['pre_cut']=equity()
        r=positions[slug];prior=r['realized']
        if kind=='open_buy':
            if cash-r['requested_reserve']<20:r['skip']='cash_reserve';continue
            r['reserved']=r['requested_reserve'];cash-=r['reserved']
        elif kind=='close_buy':
            cash+=r['reserved'];r['reserved']=D(0)
        elif kind=='open_sell':
            r['sell_size']=r['quantity'] if (r['quantity']>=r['minimum'] and r['quantity']*r['sell_limit']>=1) else 0
        elif kind=='fill_buy' and r['reserved']:
            q=min(info,r['wanted']-r['bought'])
            if not q:continue
            f=rounded_fee(r['buy_limit'],q,r['rate'],r['exponent']);spent=q*r['buy_limit']+f
            r['reserved']-=spent
            if r['reserved']<0:raise ValueError('Order reservation shortfall')
            r['basis']+=spent;r['fee']+=f;r['buy_cost']+=spent;r['bought']+=q;r['quantity']+=q
            if r['bought']==r['wanted']:cash+=r['reserved'];r['reserved']=D(0)
            r['executions'].append((at,'BUY',q,r['buy_limit'],f))
        elif kind=='fill_sell' and r.get('sell_size',0)>r['sold']:
            q=min(info,r['sell_size']-r['sold'],r['quantity'])
            f=rounded_fee(r['sell_limit'],q,r['rate'],r['exponent']);net=q*r['sell_limit']-f
            basis=r['basis'] if q==r['quantity'] else r['basis']*q/r['quantity']
            r['basis']-=basis;r['quantity']-=q;r['sold']+=q;r['fee']+=f;r['realized']+=net-basis
            r['proceeds']+=net;cash+=net;r['executions'].append((at,'SELL',q,r['sell_limit'],f))
        elif kind=='settle' and r['quantity']:
            q=r['quantity'];cash+=q*info;r['realized']+=q*info-r['basis'];r['proceeds']+=q*info
            r['basis']=D(0);r['redeemed']=q;r['quantity']=0;r['executions'].append((at,'SETTLE',q,D(info),D(0)))
        realized+=r['realized']-prior;peak=max(peak,realized);drawdown=max(drawdown,peak-realized);min_cash=min(min_cash,cash)
        if cash<0 or r['quantity']<0:raise ValueError('Unfunded trade')
    if 'pre_cut' not in snapshots:snapshots['pre_cut']=equity()
    snapshots['end']=equity()
    if snapshots['end']['reserved'] or abs(snapshots['end']['equity_at_cost']-100-realized)>D('.0000001'):
        raise ValueError('Unreconciled final cash or margin')
    def cohort(rows):
        return dict(markets=len(rows),intents=sum('wanted' in r and not r.get('skip') for r in rows),
                    bought=sum(r['bought']>0 for r in rows),exited=sum(r['sold']>0 for r in rows),
                    redeemed=sum(r['redeemed']>0 for r in rows),open=sum(r['quantity']>0 for r in rows),
                    buy_cost=sum(r['buy_cost'] for r in rows),fees=sum(r['fee'] for r in rows),
                    realized=sum(r['realized'] for r in rows),open_basis=sum(r['basis'] for r in rows))
    return dict(participation=part,summary=cohort(list(positions.values())),snapshots=snapshots,
                realized_drawdown=drawdown,min_cash=min_cash,
                by_source_date={k:cohort([r for r in positions.values() if r['source_buy'] and
                               (r['source_buy'][0]<CUT)==early]) for k,early in (('oct31_nov14',True),('nov15_end',False))},
                skip_counts=dict(Counter(r['skip'] for r in positions.values() if r['skip'])),markets=positions)


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--refresh',action='store_true')
    a=p.parse_args();archive=HERE/'fixed-input.json.gz'
    frozen=freeze() if not archive.exists() or a.refresh else json.load(gzip.open(archive))
    public=json.load(gzip.open(SOURCE))
    if public['end']!=frozen['end'] or public['start']!=frozen['start']:
        raise ValueError('Wrong wallet archive window')
    hashes={r['transaction_hash'].lower() for r in public['rows']}
    for m in frozen['markets']:
        if m['complete'] is not True:
            raise ValueError('Incomplete market-window pagination')
        for key,expected_side in (('entry_prints','SELL'),('exit_prints','BUY')):
            for stamp,price,size,tx,wallet,token,side in m[key]:
                if (tx in hashes or wallet==public['wallet'].lower() or token!=m['token'] or side!=expected_side
                    or not public['start']<=stamp<=public['end']):
                    raise ValueError('Bad same-token independent execution evidence')
    output={k:replay(frozen,part) for k,part in (('base',D(1)),('stress',D('.25')))}
    (HERE/'fixed-results.json').write_text(json.dumps(output,default=float,indent=2)+'\n')
    for k,r in output.items():print(k,r['summary'],r['snapshots']['end'],r['skip_counts'])


if __name__=='__main__':main()
