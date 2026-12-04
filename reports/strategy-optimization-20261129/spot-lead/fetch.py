"""Fetch immutable daily Binance spot bars and verify published SHA-256 checksums."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from urllib.request import urlopen

CACHE = (
    Path(__file__).resolve().parents[3]
    / "data/backtest-cache/optimization-20261129/binance-1s"
)
DAYS = [f"2026-08-{n}" for n in range(14, 22)] + ["2026-10-18"]


def fetch(day):
    name = f"BTCUSDT-1s-{day}.zip"
    url = "https://data.binance.vision/data/spot/daily/klines/BTCUSDT/1s/" + name
    path = CACHE / name
    with urlopen(url + ".CHECKSUM", timeout=30) as r:
        expected = r.read().decode().split()[0]
    if path.is_file() and sha256(path.read_bytes()).hexdigest() == expected:
        return
    with urlopen(url, timeout=45) as r:
        data = r.read()
    if sha256(data).hexdigest() != expected:
        raise ValueError(name)
    path.write_bytes(data)
    print(day, expected)


if __name__ == "__main__":
    CACHE.mkdir(exist_ok=True, parents=True)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(fetch, DAYS))
