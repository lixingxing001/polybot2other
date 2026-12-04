"""Causal price calibration of original first-valid BTC signals. Offline only."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
import gzip
import json
from math import floor, sqrt
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
BASE = ROOT / "reports/strategy-backtest-20261128/btc"
sys.path[:0] = [str(BASE), str(ROOT / "src")]
from kelly_extended import select

SIDES = ("Up", "Down")
TEST = datetime.fromisoformat("2026-11-27T00:00:00+00:00").timestamp() * 1000
RATE = 0.05


@dataclass(frozen=True)
class Quote:
    bid: float
    bid_size: float
    ask: float
    size: float
    minimum: float
    source: float
    received: float
    tick: float

    @property
    def mid(self):
        return (self.bid + self.ask) / 2

    def timely(self, now):
        return (
            0 < self.bid <= self.ask < 1
            and self.size > 0
            and all(0 <= now - t <= 3000 for t in (self.source, self.received))
        )


def tapes():
    candidates, labels, _ = select()
    frames = defaultdict(list)
    with gzip.open(BASE / "direction-input.jsonl.gz", "rt") as f:
        for kind, slug, *r in map(json.loads, f):
            if kind == "q" and slug in candidates:
                quotes = tuple(Quote(*b[:-1], float(b[-1])) for b in r[-1])
                frames[slug].append((r[0], quotes))
    signals = []
    for slug, (at, side, _, end, *_) in candidates.items():
        books = frames[slug]
        i = bisect_right([row[0] for row in books], at * 1000 + 1)
        ts, pair = books[i - 1]
        if not 0 <= ts - at * 1000 < 1.001:
            raise ValueError(f"Missing original signal frame {slug}")
        index = SIDES.index(side)
        signals.append((ts, slug, index, pair, books[i:], round(end * 1000)))
    return sorted(signals), labels


def replay(signals, labels, discount, delay, test):
    events = []
    prediction_input = {}
    for at, slug, i, quotes, later, end in signals:
        events.append((at, 1, slug, (i, quotes, later, end)))
        prediction_input[slug] = (at, i, quotes[i].mid)
        if slug in labels:
            side, published = labels[slug]
            events.append((round(published * 1000), 0, slug, side))
    events.sort()
    cash = peak = 100.0
    net = dd = fees = 0.0
    history = defaultdict(list)
    positions = {}
    counts = Counter()
    records = []
    for at, kind, slug, value in events:
        if not test and at >= TEST:
            continue
        if kind == 0:
            observed, i, mid = prediction_input[slug]
            if at <= observed:
                raise ValueError("Result was published before signal")
            history[int(mid * 10)].append((at, mid, SIDES[i] == value))
            if slug in positions:
                trade = positions.pop(slug)
                payout = trade["qty"] if trade["side"] == value else 0
                pnl = payout - trade["paid"]
                net += pnl
                cash += payout
                peak = max(peak, 100 + net)
                dd = max(dd, peak - 100 - net)
                records.append(dict(**trade, winner=value, settled_ms=at, net=pnl))
            continue
        if test and at < TEST:
            continue
        i, quotes, later, end = value
        counts["signals"] += 1
        mid = quotes[i].mid
        past = [r for r in history[int(mid * 10)] if at - 48 * 3600000 <= r[0] < at]
        if len(past) < 12:
            counts["warmup"] += 1
            continue
        historical_mid = sum(r[1] for r in past) / len(past)
        p = (sum(r[2] for r in past) + 12 * historical_mid) / (len(past) + 12)
        uncertainty = discount * sqrt(p * (1 - p) / (len(past) + 13))
        adjusted = max(0, min(1, mid + p - historical_mid))
        options = []
        for side, q in enumerate(quotes):
            limit = round(q.ask + q.tick, 8)
            if limit >= 1 or not q.timely(at):
                continue
            worst = limit * (1 + RATE * (1 - limit))
            conservative = (adjusted if side == i else 1 - adjusted) - uncertainty
            options.append((conservative - worst, side, conservative, worst, limit))
        if not options or max(options)[0] < 0.02:
            counts["edge"] += 1
            continue
        edge, side, prob, worst, limit = max(options)
        cash_budget = min(10, cash * 0.25 * edge / (1 - worst), cash)
        qty = floor((cash_budget - 0.00001) / worst * 100) / 100
        q = quotes[side]
        if qty < q.minimum or qty > q.size or qty * q.ask < 1:
            counts["size_or_budget"] += 1
            continue
        counts["orders"] += 1
        arrival = next(
            (
                (t, b[side])
                for t, b in later
                if at + delay <= t <= min(end - 1, at + 10_000)
                and min(b[side].source, b[side].received) > at + delay
                and b[side].timely(t)
            ),
            None,
        )
        if arrival is None:
            counts["timeout"] += 1
            continue
        filled, b = arrival
        if b.ask > limit or b.size < qty or qty < b.minimum or qty * b.ask < 1:
            counts["limit_or_depth"] += 1
            continue
        fee = round(qty * b.ask * RATE * (1 - b.ask), 5)
        paid = qty * b.ask + fee
        assert paid <= cash_budget + 1e-8
        cash -= paid
        fees += fee
        positions[slug] = dict(
            market=slug,
            signal_ms=at,
            arrival_ms=filled,
            side=SIDES[side],
            qty=qty,
            limit=limit,
            price=b.ask,
            fee=fee,
            paid=paid,
            historical_n=len(past),
            probability=prob,
        )
    assert abs(cash + sum(r["paid"] for r in positions.values()) - 100 - net) < 1e-6
    return dict(
        fills=len(records) + len(positions),
        settled=len(records),
        wins=sum(r["net"] > 0 for r in records),
        net=round(net, 5),
        fees=round(fees, 5),
        settled_drawdown=round(dd, 5),
        cash=round(cash, 5),
        open_cost=round(sum(p["paid"] for p in positions.values()), 5),
        counts=dict(counts),
        records=records,
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("train", "test"))
    stage = parser.parse_args().stage
    signals, labels = tapes()
    settings = (
        [0.5, 1.0]
        if stage == "train"
        else [json.loads((HERE / "train.json").read_text())["choice"]]
    )
    if settings == [None]:
        raise SystemExit("No development variant met the selection rule.")
    rows = []
    for discount in settings:
        scenarios = [
            replay(signals, labels, discount, delay, stage == "test")
            for delay in (0, 5000)
        ]
        rows.append(dict(discount=discount, scenarios=scenarios))
    eligible = [
        r
        for r in rows
        if all(s["settled"] >= 10 and s["net"] > 0 for s in r["scenarios"])
    ]
    result = dict(trials=rows)
    if stage == "train":
        best = (
            max(eligible, key=lambda r: min(s["net"] for s in r["scenarios"]))
            if eligible
            else None
        )
        result["choice"] = best["discount"] if best else None
    (HERE / f"{stage}.json").write_text(json.dumps(result, indent=2) + "\n")
    for r in rows:
        print(
            r["discount"],
            [{k: v for k, v in s.items() if k != "records"} for s in r["scenarios"]],
        )


if __name__ == "__main__":
    main()
