"""Rebuild the two real token books for every coincident BTC 5m/15m close."""
import argparse
import csv
import gzip
import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
from bisect import bisect_left, bisect_right
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[1]
CACHE = PROJECT / "data/backtest-cache/btc-nested-thresholds-20261201"
sys.path.insert(0, str(HERE.parent / "btc-all-strategies-20261130"))
from polybot2other.twap_feed import SPOT, TWAP, check_rule, forecast

POLICY = json.loads((HERE / "protocol.json").read_bytes())


def timestamp(value):
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp())


START = timestamp(POLICY["calendar_utc"]["calibration"][0])
END = timestamp(POLICY["calendar_utc"]["additional"][1])
HOURS = range(START, END, 3600)


def paths(hour):
    utc = datetime.fromtimestamp(hour, timezone.utc)
    day, hh = utc.strftime("%Y-%m-%d"), utc.strftime("%H")
    if day.startswith("2026-10-"):
        return CACHE.parent / "twap-r2/october-full" / day / hh, CACHE / utc.strftime("%Y-%m-%dT%H")
    if day < "2026-11-30":
        source = CACHE.parent / "btc-all-strategies-20261130"
    elif hh < "12":
        source = CACHE.parent / "btc-entry-calibration-20261201"
    else:
        source = CACHE / "extra"
    return source / "november" / day / hh, CACHE / utc.strftime("%Y-%m-%dT%H")


def official(hour):
    _, folder = paths(hour)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "contracts.json"
    if target.exists():
        return
    slugs = {f"btc-updown-{duration}m-{start + (900-duration*60)}": duration
             for start in range(hour, hour+3600, 900) for duration in (5, 15)}
    params = urlencode({"slug": list(slugs), "limit": 8, "closed": "true"}, doseq=True)
    url = "https://gamma-api.polymarket.com/markets?" + params
    data = json.loads(subprocess.check_output(["curl", "-fsSL", "--retry", "4", "--retry-all-errors",
                                               "--max-time", "30", url]))
    records = {}
    for row in data:
        slug = row["slug"]
        duration = slugs[slug]
        start = int(slug.rsplit("-", 1)[-1])
        check_rule(row)
        config = row["cryptoMarketConfig"]
        assert config["id"] == f"btc-{duration}m-twap-60" and config["twapLookbackSeconds"] == 60
        assert row["closed"] and row["feesEnabled"] and row["feeSchedule"]["exponent"] == 1
        sides = json.loads(row["outcomes"])
        tokens = json.loads(row["clobTokenIds"])
        outcomes = list(map(float, json.loads(row["outcomePrices"])))
        end = int(datetime.fromisoformat(row["endDate"]).timestamp())
        closed = math.ceil(datetime.fromisoformat(row["closedTime"]).timestamp())
        assert sides == ["Up", "Down"] and len(set(tokens)) == 2 and sorted(outcomes) == [0, 1]
        assert end == start + 60*duration and closed >= end
        event = row["events"][0]["eventMetadata"]
        records[slug] = dict(condition=row["conditionId"], tokens=tokens, rate=row["feeSchedule"]["rate"],
                             minimum=row["orderMinSize"], start=start, end=end, closed=closed,
                             opening=event["priceToBeat"], final=event["finalPrice"], winner=outcomes.index(1))
    assert records.keys() == slugs.keys()
    temporary = target.with_suffix(".part")
    temporary.write_text(json.dumps(records, separators=(",", ":")))
    temporary.replace(target)


def oracle(path):
    by_channel = {SPOT: {}, TWAP: {}}
    with gzip.open(path, "rt") as f:
        for row in csv.DictReader(f):
            points = by_channel[row["channel"]]
            stamp = int(row["source_ms"])
            reading = (stamp, float(row["exact_price"]), float(row["received_ms"]), int(row["snapshot"]))
            prior = points.get(stamp)
            if prior:
                assert abs(prior[1]-reading[1]) < 0.000001
            if prior is None or reading[2:] < prior[2:]:
                points[stamp] = reading
    spot = sorted(by_channel[SPOT].values())
    return by_channel[TWAP], spot, [r[0] for r in spot]


def verify_raw(source):
    manifest = json.loads((source / "manifest.json").read_bytes())
    specs = {v["file"]: v for v in manifest["files"]}
    prefix = source.parent.name + "T" + source.name
    files = {}
    for kind in ("crypto", "crypto.provenance", "twin_check"):
        name = f"{prefix}.{kind.replace('crypto','crypto.bitcoin')}.parquet"
        if name not in specs:
            name = f"{prefix}.{kind}.parquet"
        path = source / name if (source / name).is_file() else source / f"capture.{kind}.parquet"
        with path.open("rb") as f:
            assert path.stat().st_size == specs[name]["size"]
            assert hashlib.file_digest(f, "sha256").hexdigest() == specs[name]["sha256"]
        files[kind] = path
    return files


def rebuild(source, work, contracts, files):
    from nov_data import prepare_venue, vendor
    for kind in ("crypto", "crypto.provenance", "twin_check"):
        name = f"capture.{kind}.parquet"
        (work / name).symlink_to(files[kind])
    (work / "official.json").write_text(json.dumps(contracts))
    connection = vendor.connect("500MB", 1)
    conds = [bytes.fromhex(v["condition"][2:]) for v in contracts.values()]
    observed = dict(connection.execute("select market,list(distinct asset_id) from read_parquet(?) "
        "where market in (select unnest(?)) and mirror_dropped group by market",
        [str(work / "capture.crypto.parquet"), conds]).fetchall())
    connection.execute("create table mapping(market blob,canonical_token blob,complement_token blob)")
    for row in contracts.values():
        condition = bytes.fromhex(row["condition"][2:])
        tokens = [int(token).to_bytes(32, "big") for token in row["tokens"]]
        mirrored = observed.get(condition, [])
        assert len(mirrored) <= 1 and (not mirrored or mirrored[0] in tokens)
        first = mirrored[0] if mirrored else tokens[0]
        connection.execute("insert into mapping values(?,?,?)", [condition, first, next(t for t in tokens if t != first)])
    connection.execute("copy mapping to ? (format parquet)", [str(work / "token-map.parquet")])
    connection.close()
    prepare_venue(source.parent.name, work)


def hour_inputs(hour):
    from nov_data import vendor
    from october import reconstruct
    source, folder = paths(hour)
    result = folder / "pairs.json.gz"
    if result.exists():
        return
    files = verify_raw(source)
    contracts = json.loads((folder / "contracts.json").read_bytes())
    twap, spot, stamps = oracle(source / "oracle.csv.gz")
    existing_5m = source.parents[2] / (folder.name + ".gz")
    if folder.name.startswith("2026-10"):
        existing_5m = CACHE.parent / "btc-all-strategies-20261130" / (folder.name + ".gz")
    new = {k: v for k, v in contracts.items() if "-15m-" in k or not existing_5m.is_file()}
    five_books = {}
    if existing_5m.exists():
        with gzip.open(existing_5m, "rt") as f:
            for line in f:
                slug, t, up, down = json.loads(line)
                if slug in contracts:
                    five_books.setdefault(slug, {})[t] = [up, down]
    with tempfile.TemporaryDirectory(dir=folder) as scratch:
        work = Path(scratch)
        rebuild(source, work, new, files)
        c = vendor.connect("500MB", 1)
        output = []
        for start in range(hour, hour+3600, 900):
            end = start + 900
            rows = [contracts[f"btc-updown-15m-{start}"], contracts[f"btc-updown-5m-{end-300}"]]
            # Opening prices used at runtime come from their stamped oracle observation with its own receipt.
            opening = [twap.get(r["start"]*1000) for r in rows]
            for r, tick in zip(rows, opening):
                if tick:
                    assert abs(tick[1]-r["opening"]) <= .01
            books = []
            for r in rows:
                if existing_5m.exists() and r["start"] == end-300:
                    books.append(five_books.get(f"btc-updown-5m-{end-300}", {}))
                    continue
                by_side = [reconstruct(c, work/"received-events.parquet", r["condition"][2:].upper(),
                                       token, (end-300)*1000, r["minimum"], full_depth=True) for token in r["tokens"]]
                books.append({t: [side.get(t) for side in by_side] for t in set(by_side[0]) | set(by_side[1])})
            model = {}
            for left in range(15, 121, 5):
                now = (end-left)*1000
                i = bisect_left(stamps, now-32*60*1000)
                j = bisect_right(stamps, now)
                # The price threshold affects p_up only, not this forecast of the final dollar value.
                pred = forecast(1.0, end, now, spot[i:j])
                if "projected_final_twap" in pred:
                    model[left] = [pred["projected_final_twap"], pred["remaining_sigma_dollars"]]
            output.append(dict(contracts=rows, openings=opening, model=model,
                               frames=[[t, books[0].get(t), books[1].get(t)]
                                       for t in sorted(set(books[0]) | set(books[1]))]))
        c.close()
        with gzip.open(work / "result.gz", "wt", compresslevel=2) as f:
            json.dump(output, f, separators=(",", ":"))
        os.replace(work / "result.gz", result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("task", choices=["metadata", "books", "both"])
    parser.add_argument("start", type=int, nargs="?", default=0)
    parser.add_argument("end", type=int, nargs="?", default=len(HOURS))
    parser.add_argument("--october", action="store_true")
    args = parser.parse_args()
    selected = HOURS[args.start:args.end]
    if args.october:
        dates = json.loads((HERE/"execution-protocol.json").read_bytes())["independent_check_utc"]
        selected = range(*map(timestamp,dates),3600)
    if args.task in ("metadata", "both"):
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(official, selected))
        print("Contract metadata verified for", len(selected), "hours", flush=True)
    if args.task in ("books", "both"):
        with ProcessPoolExecutor(5) as pool:
            for i, _ in enumerate(pool.map(hour_inputs, selected), 1):
                if i % 12 == 0 or i == len(selected):
                    print("Finished hourly inputs", i, "/", len(selected), flush=True)
