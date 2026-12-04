"""Test a necessary maker-fill condition in every archived daily signal's possible order window."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
import subprocess
from urllib.parse import urlencode
from tail_replay import DIR, run as tail_signals

ARCHIVE = DIR / "tail-sell-tape.json.gz"


def capture(r):
    base = {"condition": r["condition"], "limit": 500, "taker_only": "true", "side": "SELL"}
    query = dict(base)
    floor = float("inf")
    ended = False
    all_sizes = []
    pages = trades = 0
    for pages in range(1, 9):
        url = "https://data-api.polymarket.com/v2/trades?" + urlencode(query)
        data = json.loads(subprocess.check_output(["curl", "-fsSL", "--retry", "2", "--retry-all-errors",
                                                   "--max-time", "14", url]))
        for t in data["data"]:
            ts = int(t["timestamp"])
            assert t["condition_id"].lower() == r["condition"].lower() and t["side"] == "SELL" and ts <= floor
            floor = ts
            if (r["cut"] <= ts <= r["cut"] + 1200 and t["token_id"] == r["token"]
                    and .03 <= float(t["price"]) <= .07):
                all_sizes.append({k:t[k] for k in ("timestamp", "price", "size", "transaction_hash")})
        trades += len(data["data"])
        ended = not data["pagination"]["has_more"]
        if ended or floor < r["cut"]:
            break
        cursor = data["pagination"]["next_cursor"]
        assert cursor and cursor != query.get("cursor")
        query["cursor"] = cursor
    return {"slug": r["slug"], "date": r["date"], "start": r["cut"], "pages": pages, "all_prints": trades,
            "complete": ended or floor < r["cut"], "sells_in_range": all_sizes}


def signals():
    # This probe is prospective to the choice to extend the previously studied months.
    selected = {r["slug"] for r in tail_signals()["daily_november_signals"]}
    with gzip.open(DIR / "tail-input.json.gz", "rt") as f:
        return [r for r in json.load(f)["quotes"] if r["slug"] in selected]


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("--fetch", action="store_true")
    args = parser.parse_args()
    if args.fetch:
        with ThreadPoolExecutor(max_workers=3) as pool:
            rows = list(pool.map(capture, signals()))
        with gzip.open(ARCHIVE, "wt") as f:
            json.dump(rows,f)
    with gzip.open(ARCHIVE, "rt") as f:
        rows = json.load(f)
    assert {r["slug"] for r in rows} == {r["slug"] for r in signals()}
    covered = [r for r in rows if r["complete"]]
    print(json.dumps({"signals": len(rows), "complete_windows": len(covered), "examined_public_sells": sum(r["all_prints"] for r in rows),
                      "windows_with_any_candidate_print": sum(bool(r["sells_in_range"]) for r in covered),
                      "candidate_prints": sum(len(r["sells_in_range"]) for r in covered),
                      "dates_with_candidate_print": [r["date"] for r in covered if r["sells_in_range"]]},indent=2))


if __name__ == "__main__":
    run()
