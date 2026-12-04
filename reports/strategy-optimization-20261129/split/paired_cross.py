"""Test the necessary top-of-book condition for a paired complete-set FOK.

Each book message must identify the correct token and market. Native
complements are never constructed. We require matching exchange timestamps
on both assets and the other quote to have actually arrived.
"""
import argparse
import gzip
import json
from collections import Counter
from pathlib import Path

try:
    import orjson
    loads = orjson.loads
except ImportError:
    loads = json.loads

HERE=Path(__file__).parent


def data(archive, name):
    with gzip.open(next(archive.rglob(f'BTC-5m-{name}-2026-10-18.jsonl.gz')), 'rb') as f:
        for line in f:
            yield loads(line)


def run(archive):
    markets={}
    for row in data(archive,'markets'):
        raw=row['raw']
        if json.loads(raw['outcomes'])!=['Up','Down'] or json.loads(raw['clobTokenIds'])!=row['token_ids']:
            continue
        markets[row['slug']]=row
    latest={}
    counters=Counter(synchronous_valid_book_pairs=0,gross_positive=0,buy_pair_positive=0,sell_pair_positive=0)
    seen=set()
    opportunities={}
    maxima={'buy_pair':float('-inf'),'sell_pair':float('-inf')}
    for r in data(archive,'best_bid_ask'):
        m=markets.get(r['slug'])
        if not m or r['asset_id'] not in m['token_ids']:
            continue
        now,source=r['recv_ms'],r['event_ts_ms']
        if not (m['start_sec']-300)*1000<=now<m['end_sec']*1000 or not 0<=now-source<=3000:
            continue
        p=r['payload']
        if p.get('asset_id')!=r['asset_id'] or p.get('market')!=m['condition_id']:
            raise ValueError('asset identity mismatch')
        idx=m['token_ids'].index(r['asset_id'])
        bid,ask=float(p['best_bid']),float(p['best_ask'])
        latest[(m['slug'],idx)]=(source,now,bid,ask)
        other=latest.get((m['slug'],1-idx))
        if not other or other[1]>now or other[0]!=source or (m['slug'],source) in seen:
            continue
        seen.add((m['slug'],source))
        if not (0<bid<ask<1 and 0<other[2]<other[3]<1):
            continue
        counters['synchronous_valid_book_pairs']+=1
        n=m['raw']['orderMinSize']
        rate=m['raw']['feeSchedule']['rate']
        fee=lambda price: rate*price*(1.-price)
        gross_buy=1-ask-other[3]
        gross_sell=bid+other[2]-1
        for k,v in (('buy_pair',gross_buy-fee(ask)-fee(other[3])-.01/n),
                    ('sell_pair',gross_sell-fee(bid)-fee(other[2])-.01/n)):
            maxima[k]=max(maxima[k],v)
            if v>1e-9:
                counters[k+'_positive']+=1
                opportunities.setdefault((m['slug'],k),(source,v))
        if gross_buy>1e-9 or gross_sell>1e-9:
            counters['gross_positive']+=1
    return dict(archive='OutcomeTick BTC-5m 2026-10-18 UTC',markets=len({slug for slug,ts in seen}),
                **counters,best_net_usd_per_share={k:round(v,8) for k,v in maxima.items()},
                candidate_markets=[{'slug':slug,'route':k,'first_source_ms':a,'net_per_share':b}
                                   for (slug,k),(a,b) in sorted(opportunities.items())])


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('archive',type=Path)
    args=p.parse_args()
    out=run(args.archive)
    (HERE/'paired-cross.json').write_text(json.dumps(out,indent=2)+'\n')
    print({k:v for k,v in out.items() if k!='candidate_markets'}, 'candidates',len(out['candidate_markets']))
