"""Replay native Polymarket binary event books from the public pmxt archive (CC BY 4.0)."""

import argparse
from collections import Counter, defaultdict
from bisect import bisect_right
from datetime import datetime, timezone
from itertools import groupby
import hashlib
import heapq
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
from polybot2other.event_pair_candidate import (
    Book,
    buy_cost as cost,
    confirm_leg,
    evaluate_pair,
    fresh,
)


DATES = ["2026-05-26", "2026-05-27", "2026-05-28"]
BASE_URL = "https://r2v2.pmxt.dev/polymarket_orderbook_{}T00.parquet"
MICRO = 1_000_000
AMOUNT = 5
MAX_AGE = 1_000
WAIT = 10_000


def best(raw, is_ask):
    levels = json.loads(raw or "[]")
    if not levels:
        return 0, 0
    # The venue orders both arrays from worst to best. Verify each book before use.
    px, size = levels[-1]
    price = int(round(float(px) * 10000))
    other_prices = (float(row[0]) for row in levels[:-1])
    if any(p < float(px) if is_ask else p > float(px) for p in other_prices):
        px, size = (min if is_ask else max)(levels, key=lambda row: float(row[0]))
        price = int(round(float(px) * 10000))
    return price, float(size)


def extract(src, dest, date):
    import duckdb

    db = duckdb.connect(config={"threads": "3"})
    day = (
        int(datetime.fromisoformat(date).replace(tzinfo=timezone.utc).timestamp())
        * 1000
    )
    r = db.execute(
        """SELECT market, asset_id, date_diff('milliseconds', TIMESTAMPTZ '1970-01-01 00:00:00+00', timestamp_received), date_diff('milliseconds', TIMESTAMPTZ '1970-01-01 00:00:00+00', timestamp), bids, asks
        FROM read_parquet(?) WHERE event_type = 'book' AND date_diff('milliseconds', TIMESTAMPTZ '1970-01-01 00:00:00+00', timestamp_received)>=? AND
        date_diff('milliseconds', TIMESTAMPTZ '1970-01-01 00:00:00+00', timestamp_received)<?""",
        [str(src), day, day + 3_600_000],
    )
    output = duckdb.connect(str(dest))
    output.execute(
        "CREATE TABLE books(market VARCHAR, token VARCHAR, rx BIGINT, src BIGINT, bid INTEGER, ask INTEGER, enough BOOLEAN)"
    )
    import pyarrow as pa

    batch = []
    while True:
        rows = r.fetchmany(2048)
        if not rows:
            break
        for market, token, rx, source, bids, asks in rows:
            bid, bid_qty = best(bids, False)
            ask, ask_qty = best(asks, True)
            batch.append(
                dict(
                    market=market.decode(),
                    token=token,
                    rx=rx,
                    src=source,
                    bid=bid,
                    ask=ask,
                    enough=bid_qty > 0 and ask_qty >= AMOUNT,
                )
            )
        if len(batch) >= 16_384:
            output.register("book_batch", pa.Table.from_pylist(batch))
            output.execute("INSERT INTO books SELECT * FROM book_batch")
            batch = []
    if batch:
        output.register("book_batch", pa.Table.from_pylist(batch))
        output.execute("INSERT INTO books SELECT * FROM book_batch")
    output.close()
    db.close()


def valid(book):
    return fresh(Book(*book))


def arrival(rows, token, sent, prior_source, limit, latency=MAX_AGE, deterioration=0):
    for row in rows:
        asset, rx, src, _, ask, _ = row
        if rx > sent + WAIT:
            break
        px = confirm_leg(
            Book(*row),
            token,
            sent,
            prior_source,
            limit,
            latency,
            deterioration(rx) if callable(deterioration) else deterioration,
        )
        if px is not None:
            return rx, src, px
    return sent + WAIT, None, 0


def one_market(market, rows, stats, latency=MAX_AGE, tick_at=None):
    last = {}
    for pos, row in enumerate(rows):
        token, rx, source, *_ = row
        if token in last and source < last[token][2]:
            continue
        last[token] = row
        if len(last) != 2 or not valid(row):
            continue
        high, low = sorted(last.values(), key=lambda b: -b[4])
        if not all(
            valid(q) and rx - q[1] <= MAX_AGE and rx - q[2] <= MAX_AGE
            for q in (high, low)
        ):
            continue
        if not 8000 <= high[4] < 9700:
            continue
        stats["observations_with_fresh_pair_and_high_price"] += 1
        sum_px = high[4] + low[4]
        stats["lowest_sum_1e4"] = min(stats["lowest_sum_1e4"], sum_px)
        if sum_px < 10000:
            stats["observations_below_par_before_fees"] += 1
        candidate = evaluate_pair(Book(*high), Book(*low), rx)
        if candidate is None:
            continue
        reserve = candidate.reserved_micro
        first_at, _, px1 = arrival(
            rows[pos + 1 :],
            high[0],
            rx,
            high[2],
            high[4],
            latency,
            (lambda t: tick_at(high[0], t)) if tick_at else 0,
        )
        second_at, px2 = first_at, 0
        if px1:
            second_at, _, px2 = arrival(
                rows[pos + 1 :],
                low[0],
                first_at,
                low[2],
                low[4],
                latency,
                (lambda t: tick_at(low[0], t)) if tick_at else 0,
            )
        return {
            "market": market,
            "signal": rx,
            "limits": [high[4], low[4]],
            "tokens": [high[0], low[0]],
            "decision_at": second_at,
            "first_at": first_at,
            "prices": [px1, px2],
            "reserve": reserve,
            "spent": cost(px1) + cost(px2),
            "fees_micro": cost(px1) + cost(px2) - AMOUNT * 100 * (px1 + px2),
            "signal_source_ms": [high[2], low[2]],
        }
    return None


def replay(src, dest, date, latency=MAX_AGE, stressed=False):
    import duckdb

    if not dest.exists():
        tmp = dest.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        extract(src, tmp, date)
        tmp.rename(dest)
    db = duckdb.connect(str(dest), read_only=True)
    stats = Counter(lowest_sum_1e4=20_000)
    tick_changes = defaultdict(list)
    if stressed:
        archive = duckdb.connect(config={"threads": "2"})
        changes = archive.execute(
            """SELECT asset_id, date_diff('milliseconds', TIMESTAMPTZ '1970-01-01 00:00:00+00', timestamp_received),
            CAST(new_tick_size * 10000 AS INTEGER) FROM read_parquet(?) WHERE event_type='tick_size_change'
            AND new_tick_size IS NOT NULL ORDER BY timestamp_received""",
            [str(src)],
        ).fetchall()
        archive.close()
        for token, at, tick in changes:
            tick_changes[token].append((at, tick))

    def tick_at(token, at):
        ticks = tick_changes[token]
        pos = bisect_right(ticks, (at, 10000))
        return ticks[pos - 1][1] if pos else 100

    stream = db.execute(
        "SELECT market, token, rx, src, bid, ask, enough FROM books ORDER BY market, rx, src, token"
    )

    def data():
        while rows := stream.fetchmany(8192):
            yield from rows

    trades = []
    for market, group in groupby(data(), key=lambda row: row[0]):
        rows = [r[1:] for r in group]
        stats["markets"] += 1
        stats["full_snapshots"] += len(rows)
        intent = one_market(market, rows, stats, latency, tick_at if stressed else None)
        if stressed and intent:
            intent["tick_at_first_arrival"] = tick_at(
                intent["tokens"][0], intent["first_at"]
            )
            intent["first_leg_tick_from_stream"] = any(
                t <= intent["first_at"] for t, _ in tick_changes[intent["tokens"][0]]
            )
        if intent:
            trades.append(intent)
    cash = 100 * MICRO
    pending = []
    for order in sorted(trades, key=lambda d: (d["signal"], d["market"])):
        while pending and pending[0][0] <= order["signal"]:
            cash += heapq.heappop(pending)[1]
        if cash < order["reserve"]:
            order["result"] = "budget_unavailable"
            continue
        cash -= order["reserve"]
        heapq.heappush(
            pending, (order["decision_at"], order["reserve"] - order["spent"])
        )
        a, b = order["prices"]
        order["result"] = (
            "paired" if b else "high_leg_only" if a else "first_leg_unfilled"
        )
        stats[order["result"]] += 1
        stats["spent_micro"] += order["spent"]
        stats["fees_micro"] += order["fees_micro"]
    cash += sum(r[1] for r in pending)
    minimum = cash + stats["paired"] * AMOUNT * MICRO - 100 * MICRO
    maximum = minimum + stats["high_leg_only"] * AMOUNT * MICRO
    assert cash == 100 * MICRO - stats["spent_micro"]
    db.close()
    return {
        "file": BASE_URL.format(date),
        "sha256": digest(src),
        "date": date,
        "coverage": dict(stats),
        "intents": len(trades),
        "end_pnl_range": [minimum / MICRO, maximum / MICRO],
        "intents_and_outcomes": trades,
    }


def digest(src):
    result = hashlib.sha256()
    with src.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--date", choices=DATES, action="append")
    args = parser.parse_args()
    args.cache.mkdir(exist_ok=True, parents=True)
    results = []
    for date in args.date or DATES:
        path = args.cache / ("day" + date[-2:] + ".parquet")
        if args.fetch and not path.exists():
            tmp = path.with_suffix(".part")
            subprocess.run(
                [
                    "curl",
                    "-fsSL",
                    "--retry",
                    "2",
                    "--max-time",
                    "500",
                    "-o",
                    str(tmp),
                    BASE_URL.format(date),
                ],
                check=True,
            )
            tmp.rename(path)
        results.append(replay(path, path.with_suffix(".duckdb"), date))
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
