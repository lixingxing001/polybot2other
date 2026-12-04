"""Summarize a fixed pre-publication day of official all-fills and taker-only wallet history."""

from collections import Counter
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
from statistics import median
import subprocess
import sys
from urllib.parse import urlencode

HERE = Path(__file__).resolve().parent
WALLET = "0xd9013df863c1ba932780857b020dfdeacedf8e14"
START = int(datetime(2026,11,29,tzinfo=timezone.utc).timestamp())
BANDS = {"tail":(.01,.02),"regular":(.33,.43)}


def trades(label, cache):
    path = cache / f"wallet-{label}.json.gz"
    if path.exists():
        with gzip.open(path,"rt") as f:
            rows = json.load(f)
    else:
        filters = dict(user=WALLET,start=START,end=START+86399,limit=1000,
                       taker_only="true" if label=="taker" else "false")
        rows, cursors = [],set()
        while True:
            response = json.loads(subprocess.check_output([
                "curl","-fsSL","--retry","4","--retry-all-errors","--max-time","30",
                "https://data-api.polymarket.com/v2/trades?" + urlencode(filters)]))
            rows.extend(response["data"])
            cursor = response["pagination"].get("next_cursor")
            if not cursor:
                break
            if cursor in cursors:
                raise ValueError("Cursor repeated")
            cursors.add(cursor)
            filters["cursor"] = cursor
        with gzip.open(path,"wt") as f:
            json.dump(rows,f)
    assert all(START<=r["timestamp"]<START+86400 and r["proxy_wallet"].lower()==WALLET for r in rows)
    assert all(a["timestamp"]>=b["timestamp"] for a,b in zip(rows,rows[1:]))
    return rows


def signature(row):
    return tuple(row[k] for k in ("timestamp","transaction_hash","token_id","side","size","price"))


def main(cache):
    cache.mkdir(parents=True,exist_ok=True)
    all_fills,takers = trades("all",cache),trades("taker",cache)
    assert not Counter(map(signature,takers))-Counter(map(signature,all_fills))
    def is_btc(r):
        return r["slug"].startswith(("btc-updown-5m-","btc-updown-15m-"))
    btc=[r for r in all_fills if is_btc(r)]
    sides={}
    for r in btc:
        if r["side"]=="BUY":
            sides.setdefault(r["slug"],set()).add(r["outcome"])
    out=dict(wallet=WALLET,start_utc=START,end_exclusive_utc=START+86400,all_fills=len(all_fills),
             taker_fills=len(takers),maker_fills=len(all_fills)-len(takers),btc_5m_15m_fills=len(btc),
             btc_taker_fills=sum(map(is_btc,takers)),sides=dict(Counter(r["side"] for r in all_fills)),
             btc_markets_bought=len(sides),btc_markets_bought_both=sum(len(v)==2 for v in sides.values()),
             assets=dict(Counter(r["slug"].split("-updown-")[0] for r in all_fills)),bands={})
    for band,(low,high) in BANDS.items():
        rows=[r for r in btc if r["side"]=="BUY" and low<=r["price"]<=high]
        sizes=[r["price"]*r["size"] for r in rows]
        out["bands"][band]=dict(buys=len(rows),gross=round(sum(sizes),2),
                                median_fill_usd=round(median(sizes),2) if sizes else None)
    (HERE/"wallet-day.json").write_text(json.dumps(out, indent=2)+"\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
