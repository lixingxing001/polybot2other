"""Freeze original, time-stamped top-of-book and sell evidence around the first band touch."""

import argparse
import gzip
import hashlib
import json
import subprocess
import sys
import tempfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
ARCHIVE = ROOT / "data/backtest-cache/twap-r2/october-full"
START = int(datetime(2026, 10, 29, tzinfo=timezone.utc).timestamp())
DAYS = 3
BANDS = {"tail": (100, 200), "regular": (3300, 4300)}  # 1 / 10,000 dollar per share


def gamma(slugs):
    query = urlencode({"slug": slugs, "closed": "true", "limit": len(slugs)}, doseq=True)
    body = subprocess.check_output([
        "curl", "-fsSL", "--max-time", "35", "--retry", "4", "--retry-all-errors",
        "https://gamma-api.polymarket.com/markets?" + query
    ])
    return json.loads(body)


def get_markets():
    expected = {f"btc-updown-{mins}m-{start}": (start, mins)
                for mins in (5, 15) for start in range(START, START + DAYS * 86400, 60 * mins)}
    slugs = sorted(expected)
    output = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        batches = pool.map(gamma, [slugs[i:i+24] for i in range(0, len(slugs), 24)])
        for rows in batches:
            for row in rows:
                slug = row["slug"]
                start, minutes = expected[slug]
                outcomes, prices, tokens = (json.loads(row[key]) for key in ("outcomes", "outcomePrices", "clobTokenIds"))
                assert slug not in output and set(outcomes) == {"Up", "Down"} and len(set(tokens)) == 2
                assert row["closed"] and sorted(prices) == ["0", "1"] and row["feesEnabled"]
                fees = row["feeSchedule"]
                assert fees["exponent"] == 1 and fees["takerOnly"] and 0 <= fees["rate"] < 1
                output[slug] = dict(slug=slug, start=start, minutes=minutes, end=start+60*minutes,
                                    condition=row["conditionId"][2:].upper(), tokens=dict(zip(outcomes,tokens)),
                                    winner=outcomes[prices.index("1")], rate=fees["rate"], minimum=float(row["orderMinSize"]))
    if output.keys() != expected.keys():
        raise ValueError(f"Gamma coverage: {len(output)}/{len(expected)}")
    return output


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def by_hour(arg):
    from october_frames import quoted, vendor

    hour, current = arg
    when = datetime.fromtimestamp(hour, timezone.utc)
    folder = ARCHIVE / when.strftime("%Y-%m-%d/%H")
    manifest = json.loads((folder/"manifest.json").read_bytes())
    inputs = [f for f in manifest["files"] if (f.get("role") in ("lean","provenance") and f.get("category")=="crypto")
              or f.get("role")=="twin_check"]
    def files(role):
        return [str(folder / f["file"]) for f in inputs if f["role"]==role]
    for entry in inputs:
        assert digest(folder/entry["file"]) == entry["sha256"], entry["file"]
    token_map = folder/"token-map.parquet"
    assert digest(token_map) == manifest["canonical_token_map"]["sha256"]
    markets = {m["condition"]: m for m in current}
    con = vendor.connect("1GB", 1)
    with tempfile.TemporaryDirectory() as scratch:
        con.execute("create temporary table selected(cond blob primary key)")
        con.executemany("insert into selected values (unhex(?))", [(c,) for c in markets])
        lean, provenance = (str(Path(scratch)/f"{n}.parquet") for n in ("book-trades","clock"))
        con.execute("create temporary table selected_rows as select * from read_parquet(?) semi join selected on market=cond "
                    "where event_type in ('book','last_trade_price')", [files("lean")])
        con.execute("copy selected_rows to ? (format parquet)",[lean])
        con.execute("copy (select p.* from read_parquet(?) p semi join selected_rows using(row_ordinal)) "
                    f"to {quoted(provenance)} (format parquet)",[files("provenance")])
        # Matched book messages can have different receive clocks. Expand only the twins
        # witnessed by the archive, using its pinned decoder and per-market token map.
        stored = vendor._stored_rows_sql(lean,provenance)
        rebuilt = vendor._rebuilt_twins_sql(lean,provenance,str(token_map))
        con.execute(f"create temporary table feed as select * from ({stored}) union all by name select * from ({rebuilt})")
        expected = con.execute("select market,event_type,sum(stored_rows+twin_rows) from read_parquet(?) "
                               "semi join selected on market=cond where event_type in ('book','last_trade_price') group by all",
                               [files("twin_check")]).fetchall()
        actual = con.execute("select market,event_type,count(*) from feed group by all").fetchall()
        assert {(m,k):n for m,k,n in actual} == {(m,k):n for m,k,n in expected if n}, folder
        sql = """
            SELECT hex(market), hex(asset_id), epoch_ms(timestamp) AS src, ceil(epoch_us(timestamp_received)/1000)::bigint AS rec,
              event_type, CASE WHEN event_type='book' THEN
                list_min(list_transform(list_filter(asks,x->x.size>0),
                              x->struct_pack(p:=(x.price*10000)::int,q:=x.size::double))) END AS ask,
              CASE WHEN event_type='book' THEN list_max(list_transform(list_filter(bids,x->x.size>0),
                              x->(x.price*10000)::int)) END AS bid,
              (price*10000)::int, size::double, transaction_hash
            FROM feed
            WHERE event_type='book' OR (event_type='last_trade_price' AND side='SELL')
        """
        rows = con.execute(sql).fetchall()
        con.close()
    per_market = defaultdict(list)
    for cond, token, src, at, kind, ask, bid, px, qty, txn in rows:
        m = markets[cond]
        side = next((s for s in ("Up","Down") if str(int(token,16)) == m["tokens"][s]), None)
        if side is None or at is None or not 0 <= at-src <= 3000:
            continue
        if not m["start"]*1000 <= src <= at < m["end"]*1000:
            continue
        if kind == "book":
            if ask is None or not 0 < ask["p"] < 10000 or (bid is not None and bid >= ask["p"]):
                continue
            per_market[m["slug"]].append([at, src, side, "q", ask["p"], ask["q"], bid or 0])
        elif txn and px and qty and qty > 0:
            per_market[m["slug"]].append([at, src, side, "s", px, qty, bytes(txn).hex() if isinstance(txn,bytes) else str(txn)])
    # Venue resolution messages include their receipt clock. The last market in each hour
    # can settle in a later hour. The caller joins all available witnesses by condition.
    resolutions = json.loads((folder / "resolutions.json").read_bytes())
    return per_market, resolutions, {entry["file"]:entry["sha256"] for entry in inputs}


def touches(market, events):
    rows = sorted(events, key=lambda x: (x[0], x[1], x[2], x[3]))
    quotes = [r for r in rows if r[3] == "q"]
    touches = {}
    for band, (low, high) in BANDS.items():
        signal = next((q for q in quotes if low <= q[4] <= high), None)
        if signal is None:
            continue
        same_time = [q for q in quotes if q[0] == signal[0] and low<=q[4]<=high]
        if len({(q[2],q[4],q[6]) for q in same_time}) != 1:
            touches[band] = {"ambiguous": True}
            continue
        # Include both execution delays and enough prints for the passive order's lifetime.
        # Strictly later venue AND receipt timestamps are required by the replay.
        touches[band] = {"signal": signal, "events": [
            r for r in rows if r[2] == signal[2] and signal[0] < r[0] <= signal[0]+36000
            and (r[3] == "s" or r[0] <= signal[0]+6000)
        ]}
    return {**market, "books": len(quotes), "touches": touches}


def main():
    sys.path.insert(0,str(ROOT/"reports/twap-r2/validation"))
    # Loads the checksum-pinned archive decoder once before parallel hour reads.
    from october_frames import vendor

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metadata", type=Path, required=True)
    args = parser.parse_args()
    if args.metadata.exists():
        markets = json.loads(args.metadata.read_bytes())
    else:
        markets = get_markets()
        args.metadata.write_text(json.dumps(markets,sort_keys=True))
    hours = list(range(START,START+DAYS*86400,3600))
    assignments = [(h,[m for m in markets.values() if h <= m["start"] < h+3600]) for h in hours]
    records, resolutions, hashes = {}, defaultdict(list), {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        for (hour, current), (events, receipts, shas) in zip(assignments,pool.map(by_hour,assignments),strict=True):
            for m in current:
                records[m["slug"]] = touches(m, events[m["slug"]])
            for cond, token, winner, at in receipts:
                resolutions[cond].append((token,winner,at))
            hashes[str(hour)] = shas
    # Last hour's settlements can arrive after UTC midnight.
    extra = ARCHIVE / "2026-11-01/00/resolutions.json"
    if extra.exists():
        for c,t,w,at in json.loads(extra.read_bytes()):
            resolutions[c].append((t,w,at))
    for m in records.values():
        witnessed = sorted({at for token,w,at in resolutions[m["condition"]]
                            if w == m["winner"] and int(token,16) == int(m["tokens"][w]) and at >= m["end"]*1000})
        m["resolved_at"] = witnessed[0] if witnessed else None
    result = {"start": START, "days": DAYS, "sha256_by_hour": hashes,
              "markets": sorted(records.values(),key=lambda m:(m["start"],m["minutes"]))}
    with gzip.GzipFile(str(HERE/"opportunities.json.gz"),"wb",mtime=0) as f:
        f.write(json.dumps(result, sort_keys=True,separators=(",",":")).encode())
    print("slots", len(records), "with books",sum(r["books"]>0 for r in records.values()),
          "with receipt",sum(r["resolved_at"] is not None for r in records.values()),flush=True)


if __name__ == "__main__":
    main()
