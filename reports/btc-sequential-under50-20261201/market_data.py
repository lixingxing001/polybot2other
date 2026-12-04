"""Load the existing receipt-time L2 archive and verify each official settlement."""
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import gzip
import json
import math
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from protocol import hours

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CACHE = ROOT / "data/backtest-cache"
OLD = CACHE / "btc-all-strategies-20261130"
LAST = CACHE / "btc-entry-calibration-20261201"
EXTRA = CACHE / "btc-nested-thresholds-20261201/extra"
OCTOBER = CACHE / "twap-r2/october-full"
GENERATED = CACHE / HERE.name
SIDES = ("Up", "Down")


@dataclass(frozen=True)
class Contract:
    slug: str
    start: int
    rate: Decimal
    minimum: int
    winner: int
    settled_ms: int


def locations(stamp):
    day, hour = datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d %H").split()
    filename = f"{day}T{hour}.gz"
    if day.startswith("2026-10-"):
        return OCTOBER / day / hour, OLD / filename
    if day < "2026-11-30":
        return OLD / "november" / day / hour, OLD / filename
    if int(hour) < 12:
        return LAST / "november" / day / hour, LAST / filename
    return EXTRA / "november" / day / hour, GENERATED / filename


def build_extra(stamp):
    source, output = locations(stamp)
    if output.is_file():
        return
    sys.path.insert(0, str(HERE.parent / "btc-nested-thresholds-20261201"))
    from prepare import rebuild, verify_raw
    from nov_data import hour
    GENERATED.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=GENERATED) as temp:
        work = Path(temp) / source.parent.name / source.name
        work.mkdir(parents=True)
        contracts = json.loads((source / "official.json").read_bytes())
        assert len(contracts) == 12
        rebuild(source, work, contracts, verify_raw(source))
        hour(work, destination=GENERATED, full_depth=True)
    assert output.is_file()


def official_receipts():
    labels = {}
    sources = (
        OCTOBER / "direction-input.jsonl.gz",
        HERE.parent / "btc-main-pair-20261130/nov-labels.jsonl.gz",
        LAST / "nov-labels.jsonl.gz",
        EXTRA / "nov-labels.jsonl.gz",
    )
    for path in sources:
        with gzip.open(path, "rb") as reader:
            for line in reader:
                record = json.loads(line)
                if path == sources[0]:
                    if record[0] != "m":
                        continue
                    _, slug, start, end, *fields = record
                    assert end == start + 300 and slug == f"btc-updown-5m-{start}"
                    record = [slug, *fields]
                slug, condition, up_token, down_token, winner, received = record
                assert slug not in labels
                labels[slug] = (condition.lower(), [up_token, down_token], winner, math.ceil(received * 1000))
    return labels


def read_hour(stamp, labels):
    source, books = locations(stamp)
    metadata = json.loads((source / "official.json").read_bytes())
    expected = [f"btc-updown-5m-{t}" for t in range(stamp, stamp + 3600, 300)]
    assert set(metadata) == set(expected)
    try:
        from orjson import loads
    except ImportError:
        loads = json.loads
    with gzip.open(books, "rb") as reader:
        lines = (loads(line) for line in reader)
        current = next(lines, None)
        for slug in expected:
            row = metadata[slug]
            start = int(slug.rsplit("-", 1)[1])
            condition, tokens, winner, receipt = labels[slug]
            assert row["config"]["id"] == "btc-5m-twap-60" and row["sides"] == list(SIDES)
            assert row["condition"].lower() == condition and row["tokens"] == tokens
            assert sorted(row["outcome_prices"]) == ["0", "1"] and row["outcome_prices"][SIDES.index(winner)] == "1"
            assert row["fees"]["exponent"] == 1 and receipt >= (start + 300) * 1000
            market = Contract(slug, start, Decimal(str(row["fees"]["rate"])), row["minimum"], SIDES.index(winner), receipt)
            frames = {}
            while current is not None and current[0] == slug:
                _, at, up, down = current
                assert at not in frames and start*1000 <= at < (start+300)*1000 and at % 1000 == 0
                frames[at] = (up, down)
                current = next(lines, None)
            yield market, frames
        assert current is None


if __name__ == "__main__":
    with ProcessPoolExecutor(4) as workers:
        list(workers.map(build_extra, [t for name, t in hours() if name == "last_four_hours"]))
    for name, stamp in hours():
        source, path = locations(stamp)
        assert path.is_file() and (source / "official.json").is_file()
    labels = official_receipts()
    print(sum(1 for _ in hours()), "archive hours ready;", len(labels), "settlement receipts", flush=True)
