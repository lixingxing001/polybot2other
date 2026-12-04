"""Freeze the later, independently captured November BTC five-minute book for validation."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
import json
import math

from extract import HERE, ROOT, digest, gamma, touches

BOOKS = ROOT / "reports/strategy-backtest-20261128/btc/direction-input.jsonl.gz"
PINNED = "333f787eb71b235825625e101cdb6c6e222e4313a4e5fbf14b0eb9f10b076b07"
START = int(datetime(2026, 11, 25,tzinfo=timezone.utc).timestamp())
SLOTS = range(START,START+3*86400,300)


def main():
    assert digest(BOOKS) == PINNED
    slots = set(SLOTS)
    markets, quotes = {}, defaultdict(list)
    with gzip.open(BOOKS,"rt") as f:
        for line in f:
            kind,slug,*row = json.loads(line)
            start = int(slug.rsplit("-",1)[1])
            if start not in slots:
                continue
            if kind == "m":
                opening,end,cond,up,down,winner,settled = row
                assert opening == start and end == start+300 and winner in ("Up","Down") and settled >= end
                markets[slug] = dict(slug=slug, start=start, minutes=5, end=end, condition=cond,
                                     tokens={"Up":up,"Down":down}, winner=winner, resolved_at=math.ceil(settled*1000))
            elif kind == "q":
                at = row[0]
                assert start*1000 <= at < (start+300)*1000
                for side,b in zip(("Up","Down"),row[-1],strict=True):
                    bid,_,ask,size,minimum,source,received,_ = b
                    if not source <= received <= at or at-source > 3000:
                        continue
                    if not (0 < bid < ask < 1 and size > 0):
                        continue
                    # The export is sampled. A strategy learns this book at the archived decision clock.
                    quotes[slug].append([at,math.floor(source),side,"q",round(ask*10000),size,round(bid*10000)])
    slugs = sorted(markets)
    with ThreadPoolExecutor(max_workers=4) as pool:
        batches = pool.map(gamma,[slugs[i:i+24] for i in range(0,len(slugs),24)])
        for batch in batches:
            for row in batch:
                m=markets[row["slug"]]
                outcomes=json.loads(row["outcomes"])
                assert m["condition"].lower()==row["conditionId"].lower()
                assert m["tokens"] == dict(zip(outcomes,json.loads(row["clobTokenIds"]),strict=True))
                assert m["winner"] == outcomes[json.loads(row["outcomePrices"]).index("1")]
                schedule=row["feeSchedule"]
                assert row["feesEnabled"] and schedule["exponent"]==1 and schedule["takerOnly"]
                m.update(rate=schedule["rate"],minimum=float(row["orderMinSize"]))
    assert all("rate" in m for m in markets.values())
    records = [touches(m,quotes[m["slug"]]) for m in sorted(markets.values(),key=lambda x:x["start"])]
    with gzip.GzipFile(str(HERE/"november.json.gz"),"wb",mtime=0) as f:
        f.write(json.dumps({"source_sha256":PINNED,"days":3,"start":START,"markets":records},
                            sort_keys=True,separators=(",",":")).encode())
    print("calendar slots",len(SLOTS),"official markets",len(records),flush=True)


if __name__ == "__main__":
    main()
