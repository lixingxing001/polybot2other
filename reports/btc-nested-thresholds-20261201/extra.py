"""Acquire the four reserved hours of raw CLOB and receive-time Chainlink observations."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import sys
import argparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "btc-entry-calibration-20261201"))
import new_data

CACHE = HERE.parents[1] / "data/backtest-cache/btc-nested-thresholds-20261201/extra"
DAY = "2026-11-30"
MIDNIGHT = int(datetime.fromisoformat(DAY).replace(tzinfo=timezone.utc).timestamp())
HOURS = [CACHE / "november" / DAY / f"{h:02d}" for h in range(16)]


def main(first, until, capture_oracle):
    assert (HERE / "protocol.json").is_file()
    CACHE.mkdir(parents=True, exist_ok=True)
    new_data.FRESH = CACHE
    new_data.HOURS = HOURS
    with ThreadPoolExecutor(4) as pool:
        groups = list(pool.map(new_data.metadata, range(first, until)))
    new_data.FRESH_START = MIDNIGHT + 12 * 3600
    new_data.FRESH_HOURS = 4
    new_data.HOURS = HOURS[12:]
    with ThreadPoolExecutor(9) as pool:
        capture = pool.submit(new_data.capture) if capture_oracle else None
        tasks = [pool.submit(new_data.receive_file, job) for group in groups for job in group]
        if capture:
            capture.result()
        for task in tasks:
            task.result()
    print("Verified raw archives", first, until, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("first", type=int, nargs="?", default=12)
    parser.add_argument("until", type=int, nargs="?", default=16)
    parser.add_argument("--without-oracle", action="store_true")
    args = parser.parse_args()
    main(args.first, args.until, not args.without_oracle)
