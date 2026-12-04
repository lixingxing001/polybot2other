"""Reconcile every historic ledger leg to the recorded quote and official contract."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, ROUND_HALF_UP
import gzip
import json
from pathlib import Path
import sqlite3
from urllib.parse import urlencode
from freeze_market_data import DEST, HERE, ROOT, curl

SCALE=1_000_000
books_file = ROOT / 'reports/strategy-backtest-20261128/btc/direction-input.jsonl.gz'


def official(slugs):
    path = DEST/'r1-official-contracts.json'
    if path.exists():
        return json.loads(path.read_text())
    def batch(group):
        q=urlencode({'closed':'true','limit':50,'slug':group},doseq=True)
        rows=json.loads(curl('https://gamma-api.polymarket.com/markets?'+q))
        return {row['slug']:dict(outcomes=json.loads(row['outcomes']),payouts=json.loads(row['outcomePrices']),
            token_ids=json.loads(row['clobTokenIds']),condition=row['conditionId'],source=row['resolutionSource'],
            config=row['cryptoMarketConfig'],fee=row['feeSchedule'],fees_enabled=row['feesEnabled'],
            opening=row['events'][0]['eventMetadata']['priceToBeat']) for row in rows}
    with ThreadPoolExecutor(5) as pool:
        data = {k:v for group in pool.map(batch,[slugs[i:i+25] for i in range(0,len(slugs),25)]) for k,v in group.items()}
    if set(data)!=set(slugs):
        raise RuntimeError(f'Absent official contracts: {len(set(slugs)-set(data))}')
    path.write_text(json.dumps(data,separators=(',',':'),sort_keys=True)+'\n')
    return data


def audit(ledger_path):
    db=sqlite3.connect('file:'+str(ledger_path.resolve())+'?immutable=1&mode=ro',uri=True)
    db.row_factory=sqlite3.Row
    rows=db.execute('select * from trades order by at_ms,id').fetchall()
    fills={(r['slug'],r['at_ms']):r for r in rows if r['action'] in ('BUY','SELL')}
    entered=sorted({r['slug'] for r in rows}); contracts=official(entered)
    findings=Counter(); actions=Counter(); gross_pnl=0; fees=0; cash=1000*SCALE
    actual=Counter(); share_weights=Counter(); minima=cash
    def check(name,condition):
        findings[name]+=int(not condition)
    for r in rows:
        qty=r['qty']; gross=r['gross']; fee=r['fee']; s=r['slug']; market=contracts[s]
        actions[r['action']]+=1
        if r['action'] in ('SELL','BUY'):
            legs=json.loads(r['legs'])
            check('leg_quantities',sum(q for p,q,g,f in legs)==qty)
            check('leg_cash',sum(g for p,q,g,f in legs)==gross)
            check('leg_fees',sum(f for p,q,g,f in legs)==fee)
            check('at_least_one_second_confirmed',r['at_ms']-r['intent_ms']>=1000)
            check('book_postdates_intent',r['source_ms']>r['intent_ms'])
            check('book_clock',r['source_ms']<=r['at_ms'])
            for p,q,g,f in legs:
                official_rate=Decimal(str(market['fee']['rate']))
                exponent=market['fee']['exponent']
                price=Decimal(p)/SCALE
                recomputed=int((q*official_rate*(price*(1-price))**exponent/10).quantize(Decimal(1),rounding=ROUND_HALF_UP))*10
                check('fee_recomputed_per_leg',f==recomputed)
            check('fee_enabled',market['fees_enabled'] and market['fee']['takerOnly'])
            check('correct_rule', market['config']['id']=='btc-5m-twap-60')
        if r['action']=='BUY':
            fair=r['p_up'] if r['side']=='Up' else 1-r['p_up']
            payout=float(market['payouts'][market['outcomes'].index(r['side'])]); share_weights.update({'units':qty,'fair_units':qty*fair,'winner_units':qty*payout,'net_entry':gross+fee})
            cash -= gross+fee; gross_pnl-=gross
        else:
            cash+=gross-fee; gross_pnl+=gross
        if r['action']=='SETTLE':
            check('settlement_payout',r['gross']==int(Decimal(str(market['payouts'][market['outcomes'].index(r['side'])]))*qty))
        minima=min(minima,cash); fees+=fee; actual[s]+=r['pnl'] or 0
    matched=0
    with gzip.open(books_file,'rt') as stream:
        for line in stream:
            kind,slug,*fields=json.loads(line)
            if slug not in contracts: continue
            c=contracts[slug]
            if kind=='m':
                start,end,condition,up,down,winner,receipt=fields
                check('token_identity',condition==c['condition'] and [up,down]==c['token_ids'] and c['outcomes']==['Up','Down'])
                check('winner',winner in c['outcomes'] and float(c['payouts'][c['outcomes'].index(winner)])==1)
                continue
            at,target,*rest=fields
            r=fills.get((slug,at))
            if r is None: continue
            matched+=1
            check('opening_target',abs(float(c['opening'])-target)<=.01)
            positive=r['action']=='BUY'
            bid,bs,ask,az,minimum,source,received,tick=rest[-1][c['outcomes'].index(r['side'])]
            check('bid_ask_source',r['source_ms']==source and source<=at and received<=at)
            check('executable_price',abs(r['gross']/r['qty']-(ask if positive else bid))<.000005)
            check('displayed_qty',r['qty']<=(az if positive else bs)*SCALE+.01)
            check('market_minimum',r['qty']+1>=minimum*SCALE)
    check('all_fill_quotes_matched',matched==len(fills))
    check('cash_conservation',cash==db.execute('select cash from wallet').fetchone()[0])
    check('realized_reconciled',sum(actual.values())==gross_pnl-fees==cash-1000*SCALE)
    n=share_weights['units']
    return dict(actions=dict(actions),gross_before_fees=gross_pnl/SCALE,total_fees=fees/SCALE,net=(gross_pnl-fees)/SCALE,
                ending_cash=cash/SCALE,min_cash=minima/SCALE,check_violations=dict(findings),matched_execution_frames=matched,
                distinct_markets=len(entered),wins=sum(x>0 for x in actual.values()),losses=sum(x<0 for x in actual.values()),
                flat=sum(x==0 for x in actual.values()),predicted_share_weighted=share_weights['fair_units']/n,
                actual_share_weighted=share_weights['winner_units']/n,entry_price_fee_weighted=share_weights['net_entry']/n)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('ledger',type=Path)
    args=parser.parse_args(); data=audit(args.ledger)
    (HERE/'r1-reconciliation.json').write_text(json.dumps(data,indent=2)+'\n')
    print(json.dumps(data))
