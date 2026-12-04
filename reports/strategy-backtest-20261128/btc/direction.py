"""Closed-loop replay of the production directional decision and budget rules.

Execute against archived top depth, then compare the IOC fills and settlements
to OutcomeTick's independent engine. No interpolated bid/ask or last-trade fills.
"""
from collections import Counter
from statistics import median
import gzip
import json
from pathlib import Path
from datetime import datetime, timezone
from polybot2other.split_ledger import SplitLedger, _book, SCALE
from outcometick import Strategy, Order
from outcometick.backtest import Dataset, run
from kelly import CUT, time_label
from export import END

HERE=Path(__file__).resolve().parent

def main_input():
    markets={}
    ticks=[]
    for kind,*r in map(json.loads,gzip.open(HERE/'direction-input.jsonl.gz','rt')):
        if kind=='m':
            rid,start,end,cond,up,down,winner,settled=r
            markets[rid]=dict(slug=rid,start=start,end=end,condition=cond,up=up,down=down)
            if winner:
                assert end<=settled<=END
                ticks.append((round(settled*1000),1,rid,winner))
        else:
            rid,at,target,stamp,ref,n,wins,books=r
            assert stamp<=at and markets[rid]['start']*1000<=at<markets[rid]['end']*1000
            ticks.append((at,0,rid,(target,stamp,ref,n,wins,books)))
    return markets,sorted(ticks)

def normalize(b,at):
    bid,bids,ask,asks,minimum,source,received,tick=b
    return _book(dict(bids=[(bid,bids)],asks=[(ask,asks)],tick=tick,min_size=minimum,
                      source_ms=source,received_ms=received,fee_rate=.05),at)

def summarize(rows):
    total=0
    peak=0
    dd=0
    dd_peak=dd_trough=0
    for r in sorted(rows,key=lambda r:(r['settled_ms'],r['slug'])):
        total+=r['pnl']
        peak=max(peak,total)
        if peak-total>dd:
            dd,dd_peak,dd_trough=peak-total,peak,total
    return dict(settled=len(rows),wins=sum(r['pnl']>0 for r in rows),net=total/SCALE,
                fees=sum(r['fees'] for r in rows)/SCALE,settlement_drawdown=dd/SCALE,
                drawdown_peak_cumulative_net=dd_peak/SCALE,drawdown_trough_cumulative_net=dd_trough/SCALE)

def production(markets,ticks,start_ms,seed=()):
    ledger=SplitLedger(':memory:',start_ms=0)
    for rid,m in markets.items():
        ledger.db.execute('insert into markets values(?,?,?,?,?,?,NULL)',
                          (rid,m['condition'],m['start'],m['end'],m['up'],m['down']))
    for row in seed:
        ledger.db.execute('insert into direction_candidates values(?,?,?,?,NULL)',row[:4])
        if row[4] is not None and row[4]<start_ms:
            ledger.settle(row[0],row[5],row[4])
    intents={}
    seed_at_cut=None
    covered=set()
    nframes=0
    first_at=last_at=None
    for at,typ,rid,payload in ticks:
        if at<start_ms: continue
        if seed_at_cut is None and at>=CUT*1000:
            seed_at_cut=ledger.db.execute('select c.*,m.winner from direction_candidates c join markets m using(slug)').fetchall()
        if typ:
            ledger.settle(rid,payload,at)
            continue
        if not first_at: first_at=at
        last_at=at
        covered.add(rid)
        nframes+=1
        if rid in intents:continue
        target,stamp,ref,n,wins,b=payload
        books={k:normalize(v,at) for k,v in zip(('Up','Down'),b)}
        sig=dict(reference_ms=stamp,reference_price=ref,target_price=target,
                 seconds_left=markets[rid]['end']-stamp//1000,samples=n,up_wins=wins)
        ledger._direction(markets[rid],books,sig,at,10*SCALE)
        row=ledger.db.execute("select data from direction_decisions where slug=?",(rid,)).fetchone()
        if row:
            decision=json.loads(row['data'])
            if decision['action']=='BUY':
                intents[rid]=dict(at=at,side=decision['side'],qty=decision['shares'],
                                  book=b[int(decision['side']=='Down')])
    settled=list(map(dict,ledger.db.execute("select * from results where arm='direction' and fills>0")))
    bought=list(ledger.db.execute("select slug,qty,gross,fee from log where arm='direction' and action='BUY'"))
    assert len(bought)==len(intents)
    for r in bought:
        intents[r[0]]['cost']=(r['gross']+r['fee'])/SCALE
    reasons=Counter()
    for row in ledger.db.execute('select data from direction_decisions'):
        v=json.loads(row[0])
        if v['action']=='SKIP':
            reason=v['reason']
            if reason.startswith('同方向同价档可成交信号'): reason='按方向和价格分组的历史校准未通过'
            reasons[reason]+=1
    first_half=[r for r in settled if markets[r['slug']]['start']<CUT]
    late=[r for r in settled if markets[r['slug']]['start']>=CUT]
    out=dict(start_utc=time_label(first_at/1000),end_utc=time_label(last_at/1000),quote_frames=nframes,
        covered_distinct_markets=len(covered),buys=len(intents),open_positions_without_official_receipt=[rid for rid in intents if rid not in {r['slug'] for r in settled}],
        known_cost_of_open=sum(v['cost'] for rid,v in intents.items() if rid not in {r['slug'] for r in settled}),
        all=summarize(settled),before_holdout=summarize(first_half),holdout=summarize(late),
        last_skip_per_market=dict(reasons))
    ledger.close()
    return out,intents,settled,seed_at_cut

class VerifyIOC(Strategy):
    """The production decision pass fixes size, side and limit before settlement.
    Reprice every resulting intent using only the captured top level in the engine.
    """
    def on_market_open(self,ctx,market):
        self.mid=market.market_id
        self.done=False

    def on_book(self,ctx,event):
        if self.done:return None
        self.done=True
        side,qty,limit=self.p['orders'][self.mid]
        return Order(side=side,size=qty,limit=limit,tif="fok")

def verify(markets,ticks,intents,settled, next_quote=False):
    if not settled:return dict(settled=0)
    inputs=[]
    frames=[]
    orders={}
    winners={rid:(at,winner) for at,ty,rid,winner in ticks if ty==1}
    expected={}
    arrival={}
    if next_quote:
        for at,kind,rid,payload in ticks:
            if kind or rid not in intents or rid in arrival: continue
            old=intents[rid]
            b=payload[-1][int(old['side']=='Down')]
            if old['at'] < b[5] <= at <= old['at']+10000 and normalize(b,at):
                arrival[rid]=(at,b)
    for row in settled:
        rid=row['slug']
        i=intents[rid]
        m=markets[rid]
        at,winner=winners[rid]
        if next_quote and rid not in arrival:continue
        submission,book=arrival[rid] if next_quote else (i['at'],i['book'])
        inputs.append(dict(market_id=rid,token_ids=[m['up'],m['down']],labels=['Up','Down'],
                           fee={'model':'polymarket-taker-v1','rate':.05},start_ts_ms=m['start']*1000,
                           trading_end_ts_ms=m['end']*1000,resolution={'outcome':winner.upper(),'resolved_ts_ms':at}))
        bid,bids,ask,asks=book[:4]
        frames.append(dict(event_type='book',market=rid,asset_id=m[i['side'].lower()],timestamp=str(submission),
                           bids=[{'price':str(bid),'size':str(bids)}],asks=[{'price':str(ask),'size':str(asks)}]))
        orders[rid]=[i['side'].upper(),i['qty'],i.get('limit',i['book'][2])]
        expected[rid]=row['pnl']/SCALE
    result=run(VerifyIOC,Dataset.from_frames(inputs,frames),params={'orders':orders},
               datasets=['book'],workers=1,fok=True)
    trades=result.trades
    if next_quote:
        waits=[arrival[mid][0]-intents[mid]['at'] for mid in expected]
        assert all(r['how']=='settled' and r['entry_px'] <= orders[r['market_id']][2]+1e-9 for r in trades)
        return dict(frozen_intents_with_official_result=len(settled),next_quote_within_10s=len(inputs),
                    no_timely_quote=len(settled)-len(inputs),filled=len(trades),no_fill=len(inputs)-len(trades),
                    median_quote_delay_ms=median(waits),fees=sum(r['fees'] for r in trades),
                    net=sum(r['pnl'] for r in trades),
                    holdout_net=sum(r['pnl'] for r in trades if markets[r['market_id']]['start']>=CUT))
    assert len(trades)==len(expected),(len(trades),len(expected),result.report.get('data_quality'))
    errors=[]
    for r in trades:
        assert r['how']=='settled'
        errors.append(abs(r['pnl']-expected[r['market_id']]))
    assert max(errors)<.0001, (max(errors),trades[0])
    return dict(settled=len(trades),framework_net=sum(r['pnl'] for r in trades),max_abs_settlement_difference=max(errors))

if __name__=='__main__':
    markets,ticks=main_input()
    out,intents,settled,seed=production(markets,ticks,0)
    out['outcometick']=verify(markets,ticks,intents,settled)
    out['next_quote_execution_sensitivity']=verify(markets,ticks,intents,settled,True)
    fresh,intents,settled,_=production(markets,ticks,CUT*1000,seed)
    fresh['outcometick']=verify(markets,ticks,intents,settled)
    print(json.dumps(dict(continuous_100=out,fresh_100_at_holdout=fresh,holdout_utc=time_label(CUT)),indent=2,ensure_ascii=False))
