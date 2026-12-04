"""Walk forward on a single MAIN shadow campaign; no service writes."""
import argparse
from collections import Counter,defaultdict
from datetime import datetime
import gzip
import hashlib
import heapq
import json
from pathlib import Path
from polybot2other.paper_execution import sweep_book,ExecutionPolicy

HERE=Path(__file__).parent
DEV_END=datetime.fromisoformat('2026-11-28T06:00:00+08:00').timestamp()
OLD_END=datetime.fromisoformat('2026-11-28T23:50:00+08:00').timestamp()
ARMS=('FAST','MAIN','MAIN_FLOOR_060','PLUS')


def choose(current,cohorts,minimum):
    now=current['decision_at']
    sums=defaultdict(lambda:[0.,0.,0,set()])
    for r in cohorts:
        when=r['started_at'];block=int(when//1800)
        if not (now-86400<=when and r['ends_at']<now and r['available']<now and
                (block+1)*1800<=now and r.get('coverage_complete') and r['round_id']!=current['round_id']):
            continue
        for key,arm in r['arms'].items():
            if arm['status']!='SETTLED':continue
            stat=sums[key]
            stat[0]+=arm['pnl']-.01*arm['shares'];stat[1]+=arm['cost'];stat[2]+=1
            stat[3].add(block)
    scores={k:v[0]/(v[1]+10.) for k,v in sums.items() if v[2]>=minimum and len(v[3])>=2}
    viable=sorted(k for k in scores if scores[k]>0)
    return max(viable,key=scores.get) if viable else None


def receipt(row,stress):
    sim=row['sim'];arrival=row['arrival'];phase=row['phase']
    if not arrival['asks']:
        if phase=='CANCELED':return 0.,0.,0.,'recorded_cancel_no_saved_depth'
        return None,None,None,'unknown_execution'
    assert row['execution_mode']=='PAPER' and sim['action']=='BUY' and sim['limit']==row['limit_price']
    assert sim['arrival_at']<=arrival['received_ms']/1000<=sim['arrival_deadline']
    def from_book(worsen):
        asks=[dict(price=round(float(x['price'])+(.01 if worsen else 0.),6),size=x['size']) for x in arrival['asks']]
        asks=[x for x in asks if x['price']<1]
        consumed={str(round(float(p)+(.01 if worsen else 0.),6)):q for p,q in row['consumed'].items()}
        return sweep_book({'asks':asks},'BUY',sim['limit'],sim['info'],notional_budget=sim['notional_budget'],
                          fraction=ExecutionPolicy().depth_fraction,consumed=consumed)
    original=from_book(False)
    if phase=='FILLED':
        assert abs(original['cash']-row['cash_spent'])<.000002,(row['id'],original,row['cash_spent'])
        assert abs(original['shares']-row['filled_shares'])<.000002
        assert abs(sum(r['cash_spent'] for r in row['fills'])-row['cash_spent'])<.000002
        assert abs(sum(r['fee'] for r in row['fills'])-row['fee'])<.000002
    elif phase=='CANCELED':
        assert original['shares']==0
    else:
        return None,None,None,'unknown_execution'
    fill=from_book(True) if stress else original
    return fill['shares'],fill['cash'],fill['fee'],'repriced_depth' if stress else 'verified_depth'


def replay(data,window,minimum,arm,stress):
    start,end=window
    decisions=sorted((r for r in data['decisions'] if start<=r['decision_at']<end),key=lambda r:r['decision_at'])
    by_arm={key:defaultdict(list) for key in data['arms']}
    for key,rows in data['arms'].items():
        for r in sorted(rows,key=lambda row:row['created_at']):
            by_arm[key][r['round_id']].append(r)
    counts=Counter();selections=Counter();actions=[]
    for d in decisions:
        key=arm or choose(d,data['cohorts'],minimum)
        if key=='ORIGINAL':key=d['candidate_key']
        if key is None:counts['abstain']+=1;continue
        selections[key]+=1;slug=d['round_id']
        rows=by_arm[key].get(slug,[])
        if not rows:counts['no_shadow_order']+=1;continue
        row=next((r for r in rows if r['created_at']>=d['decision_at']),None)
        if row is None:counts['shadow_order_predates_selection']+=1;continue
        at=row['created_at']
        if at>=end:counts['submission_after_window']+=1;continue
        actions.append((at,slug,key,row))
    cash=100.;realized=100.;peak=100.;dd=0.;min_cash=100.
    pending=[]
    holds={}
    fills=[]
    def advance(now):
        nonlocal cash,realized,peak,dd
        while pending and pending[0][0]<=now:
            ts,stage,slug,amount=heapq.heappop(pending)
            cash+=amount
            if stage==0:continue
            f=holds.pop(slug)
            net=amount-f['cash_spent']
            f['net']=net
            realized+=net
            peak=max(peak,realized);dd=max(dd,peak-realized)
    fees=0.
    for at,slug,key,row in sorted(actions):
        advance(at)
        reserve=row['requested_cash']
        if not 0<reserve<=10 or reserve>cash+1e-8:counts['budget_reject']+=1;continue
        cash-=reserve;min_cash=min(min_cash,cash);counts['orders']+=1
        q,cost,fee,evidence=receipt(row,stress)
        counts[evidence]+=1
        if q is None:
            counts['unverified_held']+=1
            continue
        confirmed=row['sim'].get('confirmed_at') or row['updated_at']
        assert confirmed>=at and 0<=cost<=reserve+1e-6
        heapq.heappush(pending,(confirmed,0,slug,reserve-cost))
        if not q:counts['zero_fill']+=1;continue
        fees+=fee
        settled=row['settled_at']
        f=dict(slug=slug,arm=key,placed=at,confirmed=confirmed,filled=row['sim']['matched_at'],
               side=row['side'],limit=row['limit_price'],shares=q,cash_spent=cost,fee=fee,settled_at=settled,net=None)
        holds[slug]=f;fills.append(f)
        if row['trade_status']=='SETTLED' and row['settlement_source']=='polymarket_official' and settled and settled>=confirmed:
            assert min(abs(row['payout']),abs(row['payout']-row['filled_shares']))<.000002
            payout=q if row['payout']>0 else 0.
            heapq.heappush(pending,(settled,1,slug,payout))
    advance(end-1e-6)
    remaining_confirm=sum(v for _,stage,_,v in pending if stage==0)
    secured=cash+remaining_confirm
    results=dict(decisions=len(decisions),selected=dict(selections),counts=dict(counts),fills=len(fills),
                 settled=sum(x['net'] is not None for x in fills),official_net=round(realized-100,6),cash=round(cash,6),
                 held_basis=round(sum(f['cash_spent'] for f in holds.values()),6),outstanding_unverified=counts['unverified_held'],
                 net_bounds=[round(secured-100,6),None if counts['unverified_held'] else round(secured+sum(f['shares'] for f in holds.values())-100,6)],
                 settled_drawdown=round(dd,6),lowest_available_cash=round(min_cash,6),fees=round(fees,6))
    return results,fills


def digest():
    return hashlib.sha256(b''.join((HERE/p).read_bytes() for p in ('study.py','protocol.md','input.gz'))).hexdigest()


def write(file,v):
    (HERE/file).write_text(json.dumps(v,indent=2,sort_keys=True)+'\n')


def run(stage):
    data=json.load(gzip.open(HERE/'input.gz'))
    if stage=='dev':
        window=(0,DEV_END)
        trials=[]
        for lower in (3,6):
            a,b=[replay(data,window,lower,None,s)[0] for s in (False,True)]
            trials.append(dict(minimum=lower,base=a,stress=b))
        chosen=max(trials,key=lambda t:(t['base']['fills']>=3,t['stress']['net_bounds'][0] if t['base']['fills']>=3 else t['base']['fills'],
                                         t['stress']['net_bounds'][0],t['minimum']))
        write('dev.json',trials);write('frozen.json',dict(minimum=chosen['minimum'],sha256=digest(),
            dev_passed=chosen['base']['fills']>=3 and min(chosen['base']['net_bounds'][0],chosen['stress']['net_bounds'][0])>0))
        print([(r['minimum'],r['base']['fills'],r['base']['official_net'],r['stress']['official_net']) for r in trials])
    else:
        frozen=json.loads((HERE/'frozen.json').read_text());assert frozen['sha256']==digest()
        for label,window in [('holdout',(DEV_END,OLD_END)),('new',(OLD_END,data['cut'])),('combined',(DEV_END,data['cut']))]:
            ac={};fills={}
            for arm in (None,'FAST','PLUS','ORIGINAL'):
                for stress in (False,True):
                    k=(arm or 'combo')+('_stress' if stress else '_base')
                    ac[k],fills[k]=replay(data,window,frozen['minimum'],arm,stress)
            overlap=len({r['slug'] for r in fills['FAST_base']}&{r['slug'] for r in fills['PLUS_base']})
            write(label+'.json',dict(utc_epoch_window=window,accounts=ac,fast_plus_overlap=overlap));write(label+'-fills.json',fills)
            print(label,[(k,v['fills'],v['official_net']) for k,v in ac.items()])
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('stage',choices=('dev','test'))
    run(p.parse_args().stage)
