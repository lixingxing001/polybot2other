"""Capture public taker prints near pre-launch source fills, in the six last-active contracts."""
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
from datetime import UTC, datetime
import gzip
import json
from pathlib import Path
import subprocess
from urllib.parse import urlencode

HERE = Path(__file__).resolve().parent


def read(name):
    with gzip.open(HERE / name, "rt") as source:
        return json.load(source)


def capture(condition_and_rows):
    condition, rows = condition_and_rows
    windows = sorted((r["timestamp"] + 5, r["timestamp"] + 90) for r in rows)
    earliest = windows[0][0]
    query = {"condition": condition, "limit": 500, "taker_only": "true"}
    source_hashes = {r["transaction_hash"].lower() for r in rows}
    floor = float("inf")
    kept = []
    exhausted = False
    total = 0
    for page in range(1, 9):
        uri = "https://data-api.polymarket.com/v2/trades?" + urlencode(query)
        payload = json.loads(subprocess.check_output(["curl", "-fsSL", "--retry", "2",
                                                      "--retry-all-errors", "--max-time", "12", uri]))
        for trade in payload["data"]:
            t = trade["timestamp"]
            assert trade["condition_id"].lower() == condition and t <= floor
            floor = t
            if trade["transaction_hash"].lower() not in source_hashes and trade["proxy_wallet"].lower() != WALLET:
                if any(a <= t <= b for a, b in windows):
                    kept.append({k: trade[k] for k in ("token_id", "side", "timestamp", "price", "size", "transaction_hash")})
        total += len(payload["data"])
        meta = payload["pagination"]
        exhausted = not meta["has_more"]
        if floor < earliest or exhausted:
            break
        assert payload["data"] and meta["next_cursor"] and meta["next_cursor"] != query.get("cursor")
        query["cursor"] = meta["next_cursor"]
    return {"condition": condition, "page_count": page, "examined_trades": total, "min_timestamp": None if total == 0 else floor,
            "exhausted": exhausted, "prints": kept}


if __name__ == "__main__":
    official = read("public-activity.json.gz")
    WALLET = official["wallet"]
    start = read("ledger.json.gz")["meta"]["start"]
    groups = defaultdict(list)
    for r in sorted(official["rows"], key=lambda x: -x["timestamp"]):
        if r["timestamp"] <= start:
            groups[r["condition_id"]].append(r)
    with ThreadPoolExecutor(max_workers=4) as pool:
        captures = list(pool.map(capture, list(groups.items())[:6]))
    with gzip.open(HERE / "prestart-tape.json.gz", "wt") as out:
        json.dump({"as_of": datetime.now(UTC).isoformat(), "contracts": captures}, out)
    print("Examined", sum(r["examined_trades"] for r in captures), "prints")
