"""按 UTC 自然日冻结 12 月 8 至 10 日的归档，后台数据库只读。"""
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import subprocess
import sys

HERE=Path(__file__).resolve().parent
ARCHIVE=HERE.parents[1]/'btc-main-pair-20261130'
START=int(datetime(2026,12,8,tzinfo=timezone.utc).timestamp())
END=START+3*86400
# 只使用复盘快照截止时已确认的结果。
CUT=1796972582
if __name__=='__main__':
    mode=sys.argv[1]
    helper=Path.home()/'.codex/backups/copy-wallet-20261210-etp0jv_3/ssh.py'
    script=(ARCHIVE/'export.py').read_text()
    before,after=script.split("if __name__=='__main__':")
    before+=f"\nSTART={START}\nEND={END}\nCUT={CUT}\nCAMPAIGNS=[ROOT/'main-r1/runs/receipt-v3-2dba8f3/shadows/MAIN/paper.sqlite3']\n"
    if mode=='labels':
        before=before.replace("paths=list(PRIMARY.values())+CAMPAIGNS+list((ROOT/'main-r1/runs').glob('*/portfolio/paper.sqlite3'))+list((ROOT/'data/strategy-experiments').glob('*.sqlite3'))", "paths=CAMPAIGNS+list(PRIMARY.values())+[ROOT/'main-r1/runs/receipt-v3-2dba8f3/portfolio/paper.sqlite3']")
    script=before+"if __name__=='__main__':"+after
    result=subprocess.run([sys.executable,str(helper),'python3','-',mode],input=script.encode(),stdout=subprocess.PIPE,check=True,timeout=300)
    raw=gzip.decompress(result.stdout)
    assert len(raw)>500 and all(isinstance(json.loads(line),list) for line in raw.splitlines())
    (HERE/f'dec-{mode}.jsonl.gz').write_bytes(result.stdout)
    print(mode,len(raw.splitlines()),len(result.stdout))
