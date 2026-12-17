"""冻结未用过的 11/30 和 12/01 UTC 自然日，验证已固定候选。"""
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
import gzip
import json
from pathlib import Path
import subprocess
import sys

HERE=Path(__file__).resolve().parent
ARCHIVE=HERE.parents[1]/'btc-main-pair-20261130'
ROOT=HERE.parents[2]
sys.path[:0]=[str(ARCHIVE),str(ROOT/'src')]
from gamma import fetch
from inputs import Contract, History, November, read

START=int(datetime(2026,11,30,tzinfo=timezone.utc).timestamp())
END=START+2*86400
CUT=1796972582


def freeze_official():
    requested=[f'btc-updown-5m-{i}' for i in range(START,END,300)]
    result={}
    with ThreadPoolExecutor(3) as pool:
        for batch in pool.map(fetch,[requested[i:i+20] for i in range(0,len(requested),20)]):
            for r in batch:
                sides,prices,tokens=[json.loads(r[k]) for k in ('outcomes','outcomePrices','clobTokenIds')]
                assert r['closed'] and sorted(prices)==['0','1'] and r['feesEnabled'] and r['feeSchedule']['takerOnly']
                result[r['slug']]=[r['conditionId'],dict(zip(sides,tokens)),sides[prices.index('1')],
                    r['feeSchedule']['rate'],r['feeSchedule']['exponent'],r['orderMinSize']]
    assert set(result)==set(requested)
    (HERE/'momentum-extra-official.json').write_text(json.dumps(result,separators=(',',':'),sort_keys=True))
    print('official',len(result),flush=True)


def freeze(mode):
    script=(ARCHIVE/'export.py').read_text()
    before,after=script.split("if __name__=='__main__':")
    before+=f"\nSTART={START}\nEND={END}\nCUT={CUT}\nCAMPAIGNS=[ROOT/'main-r1/runs/receipt-v3-2dba8f3/shadows/MAIN/paper.sqlite3']\n"
    if mode=='labels':
        before=before.replace("paths=list(PRIMARY.values())+CAMPAIGNS+list((ROOT/'main-r1/runs').glob('*/portfolio/paper.sqlite3'))+list((ROOT/'data/strategy-experiments').glob('*.sqlite3'))","paths=CAMPAIGNS+list(PRIMARY.values())+[ROOT/'main-r1/runs/receipt-v3-2dba8f3/portfolio/paper.sqlite3']")
    script=before+"if __name__=='__main__':"+after
    helper=Path.home()/'.codex/backups/copy-wallet-20261210-etp0jv_3/ssh.py'
    data=subprocess.check_output([sys.executable,str(helper),'python3','-',mode],input=script.encode(),timeout=300)
    contents=gzip.decompress(data)
    assert len(contents)>500
    (HERE/f'momentum-extra-{mode}.jsonl.gz').write_bytes(data)
    print(mode,len(contents.splitlines()),len(data),flush=True)


class Extra(November):
    def __init__(self):
        official=json.loads((HERE/'momentum-extra-official.json').read_bytes())
        self.markets={}
        for slug,condition,up,down,winner,receipt in read(HERE/'momentum-extra-labels.jsonl.gz'):
            cc,tokens,verified,rate,exponent,minimum=official[slug]
            start=int(slug.rsplit('-',1)[1])
            assert cc.lower()==condition.lower() and tokens==dict(Up=up,Down=down)
            assert verified==winner and receipt>=start+300 and slug not in self.markets
            self.markets[slug]=Contract(start,condition,up,down,rate,exponent,minimum,winner,receipt)
        assert len(official)==576
        self.history=History(read(HERE/'momentum-extra-references.jsonl.gz'))
        self.observations=defaultdict(dict)
        no_label=set()
        for typ,slug,*v in read(HERE/'momentum-extra-frames.jsonl.gz'):
            m=self.markets.get(slug)
            if m is None:
                no_label.add(slug)
                continue
            if typ=='m':
                start,end,condition,up,down=v
                assert (start,end,condition.lower(),up,down)==(m.start,m.start+300,m.cond.lower(),m.up,m.down)
            elif m.start<=v[0]<m.start+300:
                prior=self.observations[slug].setdefault(v[0],v)
                assert prior==v
        print('calendar',len(official),'receipts',len(self.markets),'observed_without_receipt',len(no_label),flush=True)


if __name__=='__main__':
    mode=sys.argv[1]
    assert mode in ('official','frames','references','labels')
    if mode=='official':
        freeze_official()
    else:
        freeze(mode)
