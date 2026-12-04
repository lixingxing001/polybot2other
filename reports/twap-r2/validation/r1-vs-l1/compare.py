"""Compare the original all-round R1 to the frozen L1 on identical captured market cohorts."""
from argparse import ArgumentParser
from bisect import bisect_left,bisect_right
from collections import Counter
from datetime import datetime,timezone
import csv,gzip,hashlib,importlib.util,io,json,math
from pathlib import Path
from zipfile import ZipFile

from polybot2other import twap_ledger as engine
from polybot2other.twap_feed import MINUTE,SIGMA_CHANGES,forecast
import replay_twap as data

HERE=Path(__file__).resolve().parent
LEAD=HERE.parents[1]/'lead'
FULL=data.ROOT/'data/backtest-cache/twap-r2/october-full'
UTC=timezone.utc
frozen=json.loads((LEAD/'frozen.json').read_text())
spec=importlib.util.spec_from_file_location('frozen_lead',LEAD/'replay.py')
lead=importlib.util.module_from_spec(spec);spec.loader.exec_module(lead)
assert hashlib.sha256((LEAD/'replay.py').read_bytes()).hexdigest()==frozen['replay_sha256']
assert engine.CONFIRM_MS==1000 and engine.ENTRY_EDGE==30_000 and engine.EXIT_EDGE==20_000


def market_fee_rates(official,markets):
    rates={}
    for slug,m in markets.items():
        v=official[slug]
        assert v['condition']==m['condition'] and v['tokens']==[m['up'],m['down']] and v['sides']==['Up','Down']
        assert v['fees_enabled'] and v['fees']['takerOnly'] and v['fees']['exponent']==1
        rates[slug]=v['fees']['rate']
    return rates


def prices_for(days):
    prices={}
    known=json.loads((LEAD/'oct36/results.json').read_text())['binance_sources']
    for day in sorted(days):
        zip_path=LEAD/'oct-binance-source'/f'BTCUSDT-1s-{day}.zip'
        assert hashlib.sha256(zip_path.read_bytes()).hexdigest()==known[day]
        with ZipFile(zip_path) as z,z.open(z.namelist()[0]) as f:
            prices.update((int(r[0])//1_000_000,float(r[4])) for r in csv.reader(io.TextIOWrapper(f)))
    return prices


def summary(ledger,markets_with_intents):
    account=ledger.snapshot(0)['account']
    peak=dd=pnl=0
    for r in ledger.db.execute('SELECT pnl FROM trades ORDER BY at_ms,id'):
        pnl+=r['pnl'] or 0;peak=max(peak,pnl);dd=max(dd,peak-pnl)
    assert abs(account['cash']+account['basis']-account['initial']-pnl/engine.SCALE)<1e-6
    return dict(entries=account['entries'],early_exits=account['early_exits'],settled=account['settlements'],
                fees=account['fees'],realized=account['realized'],cash=account['cash'],open_cost=account['basis'],
                max_realized_drawdown=dd/engine.SCALE,markets_with_intents=len(markets_with_intents))


def read_window(name,quote_root=None):
    if name=='november':
        books,spot,flags=data.BOOKS,data.SPOT,data.FLAGS
        markets,events=data.load_events(books)
        dates={'2026-11-27','2026-11-28'}
        markets={s:m for s,m in markets.items() if data.local_time(m['start']*1000)[:10] in dates}
        events=[e for e in events if e[2] in markets]
        rates={s:data.FEE_RATE for s in markets}
        with gzip.open(LEAD/'binance.csv.gz','rt') as f:prices={int(s):float(p) for s,p in csv.reader(f)}
    else:
        root=quote_root or (FULL if name=='october-full' else FULL/name)
        books,spot,flags=(root/f for f in ('direction-input.jsonl.gz','spot.csv.gz','snapshot-ms.csv.gz'))
        coverage=json.loads((root/'summary.json').read_text())
        for path in (books,spot,flags,root/'official.json'):
            assert hashlib.sha256(path.read_bytes()).hexdigest()==coverage['files'][path.name]
        markets,events=data.load_events(books)
        dates={datetime.fromtimestamp(m['start'],UTC).date().isoformat() for m in markets.values()}
        rates=market_fee_rates(json.loads((root/'official.json').read_text()),markets)
        assert len(markets)==(864 if name=='october-full' else 288)
        prices=prices_for(dates)
    return markets,events,spot,flags,prices,rates


class CountLeadIntents(engine.TwapLedger):
    observed=None
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.seen=set()
        type(self).observed=self.seen
    def observe(self,market,books,model,at):
        super().observe(market,books,model,at)
        slug=market['slug']
        if slug not in self.seen:
            row=self.db.execute('SELECT pending FROM rounds WHERE slug=?',(slug,)).fetchone()
            if row and row[0] and json.loads(row[0])['action']=='BUY':
                self.seen.add(slug)


def main(window,quote_root=None):
    markets,events,spot,flags,prices,rates=read_window(window,quote_root)
    stamps,ticks=data.load_spot(spot,flags)
    short=[]
    intent=set();quoted=set();modeled=set();paired_short=set();modeled_short=set();resolved=set();frames=0
    original=engine.TwapLedger(':memory:',entry_edge=30_000)
    for at,kind,slug,payload in events:
        m=markets[slug]
        day=(data.local_time(m['start']*1000)[:10] if window=='november' else datetime.fromtimestamp(m['start'],UTC).date().isoformat())
        if kind:
            original.settle(m,payload,at);resolved.add(slug)
            short.append((at,m,day,None,payload,None,None));continue
        strike,pair=payload
        raw={m[side]:{**data.book_from_row(book),'fee_rate':rates[slug]} for side,book in zip(('up','down'),pair)}
        assert all(b['received_ms']<=at and b['source_ms']<=at for b in raw.values())
        assert m['start']*1000<=at<m['end']*1000
        left=bisect_left(stamps,at-(SIGMA_CHANGES+1)*MINUTE-8000);right=bisect_right(stamps,at)
        model=forecast(strike,m['end'],at,ticks[left:right])
        quoted.add(slug);frames+=1
        if 'p_up' in model:modeled.add(slug)
        original.observe(m,raw,model,at)
        if slug not in intent:
            pending=original.db.execute('SELECT pending FROM rounds WHERE slug=?',(slug,)).fetchone()
            if pending and pending[0] and json.loads(pending[0])['action']=='BUY':intent.add(slug)
        remaining=m['end']-at/1000
        if remaining>120:continue
        paired_short.add(slug)
        if 'p_up' in model:
            modeled_short.add(slug)
            for label,(lag,_,_) in lead.SCENARIOS.items():
                move=lead.close_correction(prices,at,model['as_of_ms'],lag)
                dz=model['spot']*move*min(1.,model['tau_minutes'])
                z=(model['projected_final_twap']+dz-strike)/model['remaining_sigma_dollars']
                model[label]=.5*math.erfc(-z/math.sqrt(2))
        q=(pair[0][0]+pair[0][2]+2-pair[1][0]-pair[1][2])/4
        short.append((at,m,day,remaining,model,raw,q))
    r1=summary(original,intent);original.close()
    results={'R1':r1}
    original_type=engine.TwapLedger
    try:
        engine.TwapLedger=CountLeadIntents
        for scenario in lead.SCENARIOS:
            result,rows=lead.simulate(short,'L1',scenario)
            result['observed_buy_pending_markets']=len(CountLeadIntents.observed)
            results['L1_'+scenario]=result
    finally:
        engine.TwapLedger=original_type
        engine.ENTRY_EDGE=30_000
        engine.CONFIRM_MS=1000
    if window=='november':
        reference=json.loads((LEAD/'test.json').read_text())['results']
        for row in reference:
            if not row['control']:
                for field in ('entries','early_exits','settled','fees','realized','markets_with_intents','max_realized_drawdown'):
                    assert abs(results['L1_'+row['scenario']][field]-row[field])<1e-6,field
    for result in results.values():
        result['entry_rate_all_markets']=result['entries']/len(markets)
        result['entry_rate_quoted_markets']=result['entries']/len(quoted) if quoted else None
        n=result.get('observed_buy_pending_markets',result['markets_with_intents']);result['fill_rate_among_intent_markets']=result['entries']/n if n else None
    report={'window':window,'initial':1000,'max_per_market':10,'opening_markets':len(markets),'quoted_full_round':len(quoted),
            'model_full_round':len(modeled),'quoted_last_120s':len(paired_short),'model_last_120s':len(modeled_short),
            'full_market_5s_frames':frames,'official_result_receipts':len(resolved),'fees_by_market':dict(Counter(rates.values())),
            'results':results}
    (HERE/(window+'.json')).write_text(json.dumps(report,indent=2,ensure_ascii=False)+'\n')
    print(window,len(markets),len(quoted),[(k,v['entries'],v['markets_with_intents'],round(v['realized'],2),round(v['max_realized_drawdown'],2)) for k,v in results.items()])


if __name__=='__main__':
    p=ArgumentParser();p.add_argument('window',choices=['november','2026-10-29','2026-10-30','2026-10-31','october-full'])
    p.add_argument('--quote-root',type=Path,help='Previously verified October capture directory')
    args=p.parse_args();main(args.window,args.quote_root)
