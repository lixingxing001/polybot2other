"""汇总同市场覆盖与逐日联动性，防止将重叠延迟或重复交易误算为独立证据。"""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import random

HERE=Path(__file__).resolve().parent

def sample(p,d,mode):
    records=json.load(gzip.open(HERE/f'momentum-{p}-{d}s-{mode}-evidence.json.gz','rt'))
    first={}
    for r in sorted(records,key=lambda t:t['at']):
        first.setdefault(r['round'],r)
    return first

def acc(records):
    return dict(n=len(records),won=sum(r['correct'] for r in records))

def main():
    output={}
    for d in (1,3):
        sections={}
        for periods in (('oct','nov','dec'),('extra',),('oct','nov','dec','extra')):
            by_mode={}
            first={}
            for mode in ('original','crossing'):
                by_mode[mode]=sample(periods[0],d,mode)
                for p in periods[1:]:
                    further=sample(p,d,mode)
                    assert not set(further)&set(by_mode[mode])
                    by_mode[mode].update(further)
                first[mode]=acc(list(by_mode[mode].values()))
            orig,cand=by_mode.values()
            common=set(orig)&set(cand)
            overlap={m:acc([v[k] for k in common]) for m,v in by_mode.items()}
            daily=defaultdict(lambda:defaultdict(Counter))
            for m,rows in by_mode.items():
                for r in rows.values():
                    date=datetime.fromtimestamp(r['at'],timezone.utc).date().isoformat()
                    daily[date][m].update({'n':1,'wins':r['correct']})
            days=sorted(daily)
            rng=random.Random(20261211+d)
            diffs=[]
            for _ in range(10000):
                block=rng.choices(days,k=len(days))
                wins=[sum(daily[day][m]['wins'] for day in block) for m in by_mode]
                total=[sum(daily[day][m]['n'] for day in block) for m in by_mode]
                if min(total)>0:
                    diffs.append(100*(wins[1]/total[1]-wins[0]/total[0]))
            diffs.sort()
            interval=[round(diffs[int(q*(len(diffs)-1))],2) for q in (.025,.975)]
            sections['+'.join(periods)]={'mode':first,'shared_markets':overlap,'day_blocks':len(days),
                                         'paired_day_resample_difference_pp':interval,'days':daily}
        output[d]=sections
    (HERE/'momentum_summary.json').write_text(json.dumps(output,indent=2)+'\n')
    for d,section in output.items():
        print(d,[(p,{k:v for k,v in a.items() if k!='days'}) for p,a in section.items()])

if __name__=='__main__':
    main()
