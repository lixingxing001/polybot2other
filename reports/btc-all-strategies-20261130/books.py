"""Build receipt-checked L2 snapshots for every BTC contract in the common archive."""
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PREVIOUS = HERE.parent / 'btc-main-pair-20261130'
sys.path.insert(0, str(PREVIOUS))
from october import SOURCE, hour

BOOKS = ROOT / 'data/backtest-cache/btc-all-strategies-20261130'

if __name__ == '__main__':
    BOOKS.mkdir(parents=True, exist_ok=True)
    hours = sorted(p.parent for p in SOURCE.glob('2026-10-*/*/received-events.parquet'))
    with ProcessPoolExecutor(5) as workers:
        for count, filename in enumerate(workers.map(partial(hour, destination=BOOKS, full_depth=True), hours), 1):
            print(count, len(hours), filename, flush=True)
