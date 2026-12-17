"""冻结公开市场规则，用于逐场校验时间、代币、胜负和费用。"""
from concurrent.futures import ThreadPoolExecutor
import json
import sys
from december_export import HERE,ARCHIVE,START,END
sys.path.insert(0,str(ARCHIVE))
from gamma import fetch

slugs=[f'btc-updown-5m-{t}' for t in range(START,END,300)]
output={}
with ThreadPoolExecutor(3) as pool:
    for rows in pool.map(fetch,[slugs[i:i+20] for i in range(0,len(slugs),20)]):
        for r in rows:
            sides, prices, tokens=[json.loads(r[k]) for k in ('outcomes','outcomePrices','clobTokenIds')]
            assert r['closed'] and sorted(prices)==['0','1'] and r['feesEnabled'] and r['feeSchedule']['takerOnly']
            output[r['slug']]=[r['conditionId'],dict(zip(sides,tokens)),sides[prices.index('1')],r['feeSchedule']['rate'],r['feeSchedule']['exponent'],r['orderMinSize']]
assert set(output)==set(slugs),(len(output),len(slugs))
(HERE/'dec-official.json').write_text(json.dumps(output,separators=(',',':'),sort_keys=True))
print('official markets',len(output))
