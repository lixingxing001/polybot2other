"""冻结 12 月 11 日 UTC 零点至八点的市场，用于规则定型后的补充核验。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip,json,sys,subprocess
from pathlib import Path
HERE=Path(__file__).resolve().parent
OUT=HERE/'forward'
OUT.mkdir(exist_ok=True)
prev=HERE.parent/'replay'
archive=HERE.parents[1]/'btc-main-pair-20261130'
begin=int(datetime(2026,12,11,tzinfo=timezone.utc).timestamp())
end=begin+8*3600
cutoff=int(datetime(2026,12,11,9,50,tzinfo=timezone.utc).timestamp())

def export(kind):
    src=(prev/'december_export.py').read_text()
    # 复用只读导出逻辑，委托和参考价仍按同一截止条件读取。
    before,body=src.split("if __name__=='__main__':",1)
    g={'__name__':'__main__','__file__':str(prev/'december_export.py')}
    exec(before,g)
    g.update(HERE=OUT,START=begin,END=end,CUT=cutoff)
    import textwrap
    body=textwrap.dedent(body).replace('mode=sys.argv[1]',f'mode={kind!r}')
    exec(body,g)

def official():
    sys.path.insert(0,str(archive))
    from gamma import fetch
    ids=[f'btc-updown-5m-{t}' for t in range(begin,end,300)]
    result={}
    for i in range(0,len(ids),20):
        for r in fetch(ids[i:i+20]):
            sides,prices,tokens=[json.loads(r[k]) for k in ('outcomes','outcomePrices','clobTokenIds')]
            assert r['closed'] and sorted(prices)==['0','1'] and r['feesEnabled'] and r['feeSchedule']['takerOnly']
            result[r['slug']]=[r['conditionId'],dict(zip(sides,tokens)),sides[prices.index('1')],r['feeSchedule']['rate'],r['feeSchedule']['exponent'],r['orderMinSize']]
    assert set(result)==set(ids)
    (OUT/'dec-official.json').write_text(json.dumps(result))
    print(len(result),'official')

if __name__=='__main__':
    if sys.argv[1]=='official':official()
    else:export(sys.argv[1])
