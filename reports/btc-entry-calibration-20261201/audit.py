"""Cross-check late-book fills, settlement receipts, fees and realized drawdowns for the study."""
from collections import defaultdict
from datetime import datetime, timezone
import gzip
from hashlib import sha256
import json
from math import fsum, isclose
from statistics import mean
from study import EDGE, FRESH, HERE, KEYS, ORIGINAL, archive, inputs
from verify_wallets import check_order, framework_buys, metrics


def read(path):
    return json.loads(gzip.decompress(path.read_bytes()))


def original_attribution():
    results={}
    for key in KEYS:
        ts=read(ORIGINAL/(key+'.json.gz'))['trades']
        assert all(t['status']=='SETTLED' and t['settled_at']>=int(t['round_id'].rsplit('-',1)[1])+300 for t in ts)
        gains=[t['pnl'] for t in ts if t['pnl']>0]
        losses=[t['pnl'] for t in ts if t['pnl']<0]
        assert len(ts)==len(gains)+len(losses)
        fee=fsum(t['fee'] for t in ts);net=fsum(t['pnl'] for t in ts)
        results[key]=dict(entries=len(ts),wins=len(gains),mean_signal=mean(t['confidence'] for t in ts),
            mean_winner=mean(gains),mean_loser=mean(losses),net=net,fees=fee,net_before_fees=net+fee,
            observed_payoff_break_even=abs(mean(losses))/(mean(gains)-mean(losses)))
    league=read(ORIGINAL/'league.json.gz')
    def entries(key):
        return sorted((t['round_id'],t['side'],t['submitted_at'],t['matched_at'],t['filled_shares'],t['cash'])
                      for t in league[key]['orders'] if t['action']=='BUY')
    base=entries('exit_settle')
    exits={}
    for key in ('exit_settle','exit_confirm','exit_cash','exit_scratch','control_060'):
        assert entries(key)==base
        exits[key]=dict(entries=len(base),net=league[key]['realized'],
                        difference_to_holding=league[key]['realized']-league['exit_settle']['realized'])
    return results,exits


def fresh_coverage():
    official=json.loads((FRESH/'november'/'official.json').read_bytes())
    import csv
    opens={int(s.rsplit('-',1)[1])*1000:r['official_open'] for s,r in official.items()}
    seen=set()
    with gzip.open(FRESH/'nov-oracle.csv.gz','rt') as f:
        for row in csv.DictReader(f):
            t=int(row['source_ms'])
            if row['channel']=='price.crypto.twap' and t in opens:
                assert abs(float(row['exact_price'])-opens[t]) <= .01
                seen.add(t)
    return dict(expected_markets=len(opens),official_openings_verified=len(seen),
                archive_hours=len(list((FRESH/'november').glob('*/*/hashes.json'))))


def main():
    labels={}
    for path in (archive.PREVIOUS/'nov-labels.jsonl.gz',FRESH/'nov-labels.jsonl.gz'):
        for slug,cond,up,down,winner,at in inputs.read(path):
            assert slug not in labels
            labels[slug]=(winner,at)
    assert len(labels)==1584
    cases={}
    quote_keys=set()
    for section in ('previous','new'):
        for key in KEYS:
            for version in ('original','corrected'):
                for delay in ((1,) if section=='previous' else (1,3)):
                    run=read(HERE/f'{section}-{key}-{version}-{delay}s.json.gz')
                    assert run['calendar_markets']==(1440 if section=='previous' else 144)
                    assert run['frames']==300*run['calendar_markets'] and run['initial_balance']==1000 and run['rule']['stake_dollars']==20
                    cases[section,key,version,delay]=run
                    quote_keys.update((t['round_id'],int(t['arrival']*1000),t['side']) for t in run['trades'])
    books={}
    for root in (archive.BOOKS,FRESH):
        for p in sorted(root.glob('2026-11-*T*.gz')):
            for slug,t,up,down in inputs.read(p):
                for side,book in (('Up',up),('Down',down)):
                    k=slug,t,side
                    if k in quote_keys:
                        assert k not in books and book
                        books[k]=book
    assert books.keys()==quote_keys
    all_buys=[];stats={};checked=0
    for (section,key,version,delay),run in cases.items():
        prior={};days=defaultdict(list)
        trades=run['trades']
        for t in trades:
            slug=t['round_id'];winner,receipt=labels[slug]
            assert t['status']=='SETTLED' and t['winner']==winner and t['settled_at']>=receipt
            assert t['confirm']>=t['submitted']+12 and t['arrival']>=t['submitted']+delay
            assert t['requested_cash']==20 and 0<t['stake']<=20 and t['fee']>=0
            payout=t['shares'] if t['side']==winner else 0
            assert isclose(t['payout'],payout,abs_tol=.000002) and isclose(t['pnl'],payout-t['stake'],abs_tol=.000002)
            if version=='corrected':
                assert t['stake']/t['shares']+EDGE <= t['confidence']+.000001
            o=dict(round_id=slug,side=t['side'],action='BUY',submitted_at=t['submitted'],matched_at=t['arrival'],
                fee_rate=t['fee_rate'],fee_exponent=1,limit_price=t['limit'],filled_shares=t['shares'],fee=t['fee'],cash=t['stake'])
            checked+=check_order(o,books[slug,int(t['arrival']*1000),t['side']],prior)
            all_buys.append(o)
            day=datetime.fromtimestamp(t['submitted'],timezone.utc).date().isoformat()
            days[day].append(t['pnl'])
        summary=metrics(run['name'] if 'name' in run else key,[t['pnl'] for t in trades],
            [(t['settled_at'],t['pnl']) for t in trades],run['cash'])
        summary.update(fees=fsum(t['fee'] for t in trades),fresh_two_sides=run['ready_with_both_sides'],
                       mean_all_in_entry_cost=mean(t['stake']/t['shares'] for t in trades) if trades else None,
                       cost_per_share=fsum(t['stake'] for t in trades)/fsum(t['shares'] for t in trades) if trades else None,
                       entry_day_pnl={d:fsum(v) for d,v in sorted(days.items())})
        stats.setdefault(section,{}).setdefault(key,{}).setdefault(version,{})[str(delay)]=summary
    validation=framework_buys(all_buys,books,labels)
    assert validation['filled_buys_checked']==sum(len(s['trades']) for s in cases.values())
    validation.update(accounts_checked=len(cases),matched_ladder_levels_checked=checked)
    attr,exits=original_attribution()
    report=dict(protocol_sha256=sha256((HERE/'protocol.json').read_bytes()).hexdigest(),
        original_wallets=attr,matched_exits=exits,fresh_coverage=fresh_coverage(),replays=stats,audit=validation)
    assert report['fresh_coverage']['archive_hours']==12
    (HERE/'results.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(validation,report['fresh_coverage'])


if __name__=='__main__':
    main()
