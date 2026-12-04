"""Regenerate first $5-depth-qualified MAIN signal per market from sampled historical L1.

This is a separate historical cohort. It is never inserted into a running Kelly campaign.
"""
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from math import ceil
import json
from prepare import rows
from export import END
from kelly import HERE,CUT,time_label
from polybot2other.strategy import input_from_snapshot, RealBtcFiveMinuteStrategy
from polybot2other.models import MarketRound
from polybot2other.kelly_model import KellyModel
from polybot2other.main_r1_execution import _fee_safe_ceiling
from polybot2other.paper_execution import buy_terms,sweep_book,QuotedOrderUnavailable,ExecutionPolicy
from polybot2other.kelly_execution import size_order
from polybot2other.shared_market_inputs import quote_error
from outcometick import Strategy, Order
from outcometick.backtest import Dataset,run

def select():
    prices={}
    for k,*r in rows(HERE/'prices.jsonl.gz'):
        if k=='config': config=r[0]
        else: prices[r[0],ceil(r[1]*1000)] = (r[1],r[2])
    strategy=RealBtcFiveMinuteStrategy(SimpleNamespace(**config))
    states={}
    candidates={}
    labels={}
    lost=0
    for kind,*r in rows(HERE/'direction-input.jsonl.gz'):
        if kind=='m':
            rid,start,end,condition,up,down,winner,reported=r
            states[rid]=(start,end,condition,up,down)
            if winner: labels[rid]=(winner,reported)
            continue
        rid,ts,target,*_,books=r
        if rid in candidates:continue
        fields=prices.get((rid,ts))
        if not fields:
            lost+=1
            continue
        at,price=fields
        start,end,condition,up,down=states[rid]
        market=MarketRound(rid,'BTC',start,end,target,condition_id=condition,up_token=up,down_token=down)
        quotes={}
        for side,b,token in zip(('Up','Down'),books,(up,down)):
            bid,bids,ask,asks,minimum,source,receipt,tick=b
            quotes[side]=dict(token_id=token,best_bid=bid,bid_size=bids,best_ask=ask,ask_size=asks,
                 bids=[{'price':bid,'size':bids}],asks=[{'price':ask,'size':asks}],source_ms=source,
                 updated_at_ms=source,received_ms=receipt,min_order_size=minimum,tick_size=tick)
        if any(quote_error(market,quotes,side,at) for side in quotes):continue
        data=input_from_snapshot(market,{'price':price,'quotes':quotes},now_ts=at)
        opts={k:config[k] for k in ('market_data_mode','price_source_mode','anti_bot_guard_mode')}
        sig=strategy.signal(data,**opts)
        if sig.side not in ('Up','Down'):continue
        book=quotes[sig.side]; info=dict(fee_rate=.05,fee_exponent=1.,tick_size=book['tick_size'])
        raw_ceiling=round(min(config['max_entry_price'],max(sig.entry_price,sig.confidence-config['min_edge'])),4)
        cap=_fee_safe_ceiling(sig.confidence,config['min_edge'],raw_ceiling,info)
        if cap is None or book['best_ask']>cap+1e-12:continue
        try:terms=buy_terms(5.,cap,info,book)
        except QuotedOrderUnavailable:continue
        quote=sweep_book(book,'BUY',terms['limit'],info,notional_budget=terms['notional_budget'])
        if not quote['full'] or not quote['shares']:continue
        cost=quote['cash']/quote['shares']
        if sig.confidence-cost+1e-12<config['min_edge']:continue
        candidates[rid]=(at,sig.side,sig.confidence,end,cost,cap,book,info)
    return candidates,labels,lost

class KellyArrival(Strategy):
    def on_book(self,ctx,event):
        if getattr(self,'done',False): return None
        self.done=True
        return Order(side=self.p['side'],limit=self.p['limit'],size=self.p['qty'])

def verify_arrival(rid,winner,settled,side,at,quotes,terms,qty):
    token=[quotes[s]['token_id'] for s in ('Up','Down')]
    market={'market_id':rid,'token_ids':token,'labels':['Up','Down'],
            'fee':{'model':'polymarket-taker-v1','rate':.05},
            'resolution':{'outcome':winner.upper(),'resolved_ts_ms':round(settled*1000)}}
    b=quotes[side]
    frame={'event_type':'book','market':rid,'asset_id':b['token_id'],'timestamp':str(round(at*1000)),
           'bids':[[b['best_bid'],b['bid_size']]],'asks':[[b['best_ask'],b['ask_size']]]}
    market_data=Dataset.from_frames([market],[frame])
    result=run(KellyArrival,market_data,params={'side':side.upper(),'limit':terms['limit'],'qty':qty},datasets=['book'],workers=1)
    if result.report.get('data_quality',{}).get('rejected_markets'):raise ValueError('Kelly arrival market rejected')
    assert result.report['strategy_on_resolved']['markets']==1
    return len(result.trades)

def main():
    signals,outcomes,missing=select()
    events=[(v[0],0,k,v) for k,v in signals.items()]
    events.extend((v[1],1,k,v[0]) for k,v in outcomes.items() if k in signals)
    counts=Counter()
    train=val=oos=0
    eligible=[]
    arrivals=json.loads((HERE/'kelly-arrival.json').read_text())
    policy=ExecutionPolicy()
    confirmations={a:[] for a in ('fixed','k01','k025')}
    with TemporaryDirectory() as folder:
        now=min(x[0] for x in events)-1
        model=KellyModel(Path(folder).resolve()/'offline.sqlite3',clock=lambda:now)
        for now,ty,rid,v in sorted(events):
            if ty:
                model.resolve(rid,v,now)
                continue
            at,side,score,end,cost,cap,book,info=v
            pred=model.observe(rid,side,score,end-at,at,end,cost)['prediction']
            oos+=int(at>=CUT)
            train=max(train,pred['training']['markets'])
            val=max(val,pred['validation']['markets'])
            if pred['ready']:
                safe=_fee_safe_ceiling(pred['p_conservative'],0.,cap,info)
                pre={}
                for name,fraction in [('fixed',None),('k01',.1),('k025',.25)]:
                    size=None if safe is None else size_order(book,info,safe,pred['p_conservative'],1000,10,fraction,paper_limit=10)
                    pre[name]=bool(size and size['allowed'])
                    if not pre[name]:continue
                    if rid not in arrivals:raise ValueError(f'Missing archived arrival evidence for {rid}')
                    receipt=None
                    due=at+policy.arrival_floor_seconds
                    for arrival in arrivals[rid]:
                        frame_at=arrival['at']
                        if not due<=frame_at<=due+policy.max_poll_lateness_seconds:continue
                        b=arrival['quotes'].get(side) or {}
                        if b.get('token_id')!=book['token_id'] or b.get('tick_size')!=info['tick_size']:continue
                        if not due*1000<=b.get('received_ms',0)<=frame_at*1000:continue
                        if not 0<=frame_at*1000-b.get('source_ms',0)<=3000:continue
                        receipt=(frame_at,b,arrival['quotes'])
                        break
                    if not receipt:
                        confirmations[name].append(dict(round=rid,state='unknown'))
                        continue
                    frame_at,b,arrival_quotes=receipt
                    observed={**b,'asks':[{'price':b['best_ask'],'size':b['ask_size']}]}
                    terms=size['terms']
                    fill=sweep_book(observed,'BUY',terms['limit'],info,notional_budget=terms['notional_budget'],fraction=policy.depth_fraction)
                    framework_fills=verify_arrival(rid,*outcomes[rid],side,frame_at,arrival_quotes,terms,size['quote']['shares'])
                    assert bool(framework_fills)==bool(fill['shares'])
                    confirmations[name].append(dict(round=rid,framework_fills=framework_fills,cap=terms['limit'],budget=size['amount'],ask=b['best_ask'],
                        arrived_at=frame_at,source_ms=b['source_ms'],received_ms=b['received_ms'],shares=fill['shares'],cost=fill['cash'],fees=fill['fee'],
                        state='filled' if fill['shares'] else 'verified_zero_fill'))
                    # A changed tape with a non-zero fill needs the full independent cash, settlement and risk path.
                    if fill['shares']>0:raise ValueError('New positive fill requires chronological wallet replay')
                counts['ready']+=1
                eligible.append(dict(round=rid,side=side,at=at,p=pred['p_conservative'],quoted_cost=cost,
                                     simple_pre_order_sizing=pre))
            else:
                counts['training' if not pred['training']['sufficient'] else
                       'insufficient_validation' if pred['validation']['markets']<30 or pred['validation']['blocks']<8 else 'failed_validation']+=1
        model.close()
    margins=[a['p']-a['quoted_cost'] for a in eligible]
    sizing_accepted={name:sum(a['simple_pre_order_sizing'][name] for a in eligible) for name in ('fixed','k01','k025')}
    return dict(sizing_pass_by_arm=sizing_accepted,arrival_results=confirmations, 
                highest_eligible_net_edge=max(margins,default=None),
                lowest_eligible_net_edge=min(margins,default=None),window_start_utc=time_label(min(v[0] for v in signals.values())),
                window_end_utc=time_label(max(v[0] for v in signals.values())),unique_candidates=len(signals),
                known_official_labels=len(set(outcomes)&set(signals)),holdout_candidates=oos,
                missing_source_frames_before_first_signal=missing,gate_outcomes=counts,
                largest_same_bucket_completed_at_decision=train,max_forward_labels_at_decision=val,eligible=eligible)
if __name__=='__main__':
    print(json.dumps(main(),indent=2,ensure_ascii=False))
