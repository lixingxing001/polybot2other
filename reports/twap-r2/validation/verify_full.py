"""Check the final frozen October replay files at their public interface."""
from collections import Counter
import gzip
import hashlib
import json
from pathlib import Path
from freeze_market_data import HERE,DEST,digest


def verify(folder):
    summary=json.loads((folder/'summary.json').read_text())
    contracts=json.loads((folder/'official.json').read_text())
    markets={}; seen=set(); distinct=set(); clock_age=0; rates=Counter()
    for p,expected in summary['files'].items():
        if expected!=digest(folder/p): raise ValueError('Frozen file digest mismatch '+p)
    with gzip.open(folder/'direction-input.jsonl.gz','rt') as stream:
        for line in stream:
            row=json.loads(line); typ,slug=row[:2];m=contracts[slug]
            if typ=='m':
                _,_,start,end,condition,up,down,winner,when=row
                if slug in markets or condition!=m['condition'] or [up,down]!=m['tokens'] or start+300!=end: raise ValueError(slug)
                if winner is not None and (when<end or winner!=m['sides'][m['outcome_prices'].index('1')]):raise ValueError('Result receipt '+slug)
                markets[slug]=(start,end)
                rate=m['fees']; rates[str((rate['rate'],rate['exponent'],rate['takerOnly']))]+=1
            else:
                at,target=row[2:4]; pair=row[-1];start,end=markets[slug]; ident=(slug,at)
                if (ident in seen or not start*1000<=at<end*1000 or at%5000 or len(pair)!=2 or abs(target-m['official_open'])>.01):
                    raise ValueError('Quote time or target '+slug)
                seen.add(ident);distinct.add(slug)
                for bid,bq,ask,aq,minimum,src,rec,tick in pair:
                    if not (0<bid<ask<1 and min(bq,aq,minimum)>0 and min(src,rec)>=at-3000 and max(src,rec)<=at and float(tick)>0):
                        raise ValueError('Quote source, age or depth '+slug)
                    clock_age=max(clock_age,at-src)
    if set(markets)!=set(contracts):raise ValueError('Market universe incomplete')
    opens=sum(h.get('opening_unavailable',0) for h in summary['coverage_by_hour'].values())
    info=dict(markets=len(markets),quoted_markets=len(distinct),verified_5s_frames=len(seen),opening_unavailable=opens,
              no_eligible_quote_after_opening=len(markets)-len(distinct)-opens,missing_official=summary['official_receipt_missing'],
              max_quote_age_ms=clock_age,fee_rate_exponent_taker=rates)
    uncompressed={}
    for p in ('direction-input.jsonl.gz','spot.csv.gz','snapshot-ms.csv.gz'):
        with gzip.open(folder/p,'rb') as f:uncompressed[p]=hashlib.file_digest(f,'sha256').hexdigest()
    info['uncompressed_sha256']=uncompressed
    return info


if __name__=='__main__':
    full=DEST/'october-full'
    info={p.name:verify(p) for p in sorted(full.glob('2026-10-*'))}
    info['overall']=verify(full)
    report_path=HERE/'october-full-coverage.json'
    combined=json.loads(report_path.read_text()); combined['verified_input']=info
    report_path.write_text(json.dumps(combined,indent=2)+'\n')
    print(json.dumps({k:{n:r[n] for n in ('markets','quoted_markets','verified_5s_frames','opening_unavailable','no_eligible_quote_after_opening','missing_official')} for k,r in info.items()}))
