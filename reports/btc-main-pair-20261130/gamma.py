"""Freeze the contract-specific official fee, minimum size, outcome and token identity."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import json
import subprocess
from urllib.parse import urlencode

HERE=Path(__file__).resolve().parent


def fetch(slugs):
    query=urlencode({'slug':slugs,'closed':'true','limit':len(slugs)},doseq=True)
    return json.loads(subprocess.check_output(['curl','-fsSL','--max-time','30','--retry','3','--retry-all-errors','https://gamma-api.polymarket.com/markets?'+query]))


if __name__=='__main__':
    start=int(datetime(2026,11,25,tzinfo=timezone.utc).timestamp())
    slugs=[f'btc-updown-5m-{t}' for t in range(start,start+5*86400,300)]
    contracts={}
    with ThreadPoolExecutor(4) as pool:
        for batch in pool.map(fetch,[slugs[i:i+24] for i in range(0,len(slugs),24)]):
            for row in batch:
                sides,prices,tokens=(json.loads(row[k]) for k in ('outcomes','outcomePrices','clobTokenIds'))
                assert row['closed'] and sorted(prices)==['0','1'] and row['feesEnabled'] and row['feeSchedule']['takerOnly']
                contracts[row['slug']]=[row['conditionId'],dict(zip(sides,tokens)),sides[prices.index('1')],row['feeSchedule']['rate'],row['feeSchedule']['exponent'],row['orderMinSize']]
    assert set(slugs)==set(contracts)
    (HERE/'nov-official.json').write_text(json.dumps(contracts,sort_keys=True,separators=(',',':'))+'\n')
