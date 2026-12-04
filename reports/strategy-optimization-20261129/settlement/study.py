"""Offline cash-account replay of a forecast from the elapsed part of a 60s fixing."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import gzip
import json
import math
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
BASE = ROOT / "reports/strategy-backtest-20261128/btc"
CACHE = ROOT / "data/backtest-cache/optimization-20261129"
ARCHIVE = ROOT / "data/backtest-cache/outcometick/polymarket-data-samples"
SIDES = ("Up", "Down")
START = 100.0


@dataclass(frozen=True)
class Quote:
    price: float
    size: float
    minimum: float
    source: int
    receipt: int
    bid: float

    def fresh(self, now):
        return (
            0 < self.bid < self.price < 1
            and self.size > 0
            and self.minimum > 0
            and 0 <= now - self.source <= 3000
            and 0 <= now - self.receipt <= 3000
        )


def load_spot(path, archive):
    times, records = [], []
    with gzip.open(path, "rt") as f:
        for row in csv.DictReader(f):
            stamp = int(row["feed_ts_ms" if archive else "source_ms"])
            rx = math.ceil(float(row["recv_ms" if archive else "received_ms"]))
            price = float(row["value" if archive else "price"])
            if stamp > 0 and price > 0 and math.isfinite(price):
                times.append(stamp)
                records.append((stamp, rx, price))
    if any(a >= b for a, b in zip(times, times[1:])):
        raise ValueError("Spot records must be unique and sorted by source timestamp")
    return times, records


def closing_score(feed, at, end, opening):
    left = (end - at) / 1000
    if not 12 <= left <= 55 or not opening:
        return None
    times, rec = feed
    samples = [
        (t // 1000, p)
        for t, rx, p in rec[bisect_right(times, at - 65_000) : bisect_right(times, at)]
        if rx <= at
    ]
    if len(samples) < 51 or at - samples[-1][0] * 1000 > 4000:
        return None
    locked = [p for sec, p in samples if sec * 1000 > end - 60_000]
    if not locked or len(locked) < 0.85 * (60 - left):
        return None
    spot = samples[-1][1]
    projection = (sum(locked) / len(locked) * (60 - left) + left * spot) / 60
    squared = sum(
        (math.log(q / p) ** 2) / (u - t)
        for (t, p), (u, q) in zip(samples, samples[1:])
        if u > t
    )
    sigma = max(0.0003 / math.sqrt(60), math.sqrt(squared / max(1, len(samples) - 1)))
    age = (at - samples[-1][0] * 1000) / 1000
    se = spot * sigma * (left / 60) * math.sqrt(left / 3 + age)
    return (projection - opening) / se


def november(window):
    official, op, events = {}, {}, []
    for kind, *r in map(json.loads, gzip.open(BASE / "direction-input.jsonl.gz", "rt")):
        slug = r[0]
        if kind == "m":
            _, start, end, _, _, _, winner, settled = r
            op[slug] = start * 1000
            if window[0] <= start * 1000 < window[1]:
                official[slug] = (round(settled * 1000), winner) if winner else None
        elif slug in official and (op[slug] + 300000 - r[1]) <= 58_000:
            _, at, target, _, _, _, _, books = r
            qs = [Quote(b[2], b[3], b[4], b[5], b[6], b[0]) for b in books]
            events.append((at, slug, target, qs))
    return events, op, official, 0.05, load_spot(CACHE / "nov-spot.csv.gz", False)


def october():
    def get(dataset):
        return next(ARCHIVE.rglob(f"BTC-5m-{dataset}-*.jsonl.gz"))

    op, official, tokens, open_px, minimum = {}, {}, {}, {}, {}
    start = int(datetime.fromisoformat("2026-10-18T00:00:00+00:00").timestamp() * 1000)
    for r in map(json.loads, gzip.open(get("markets"), "rt")):
        if not start <= r["start_sec"] * 1000 < start + 86_400_000:
            continue
        raw = r["raw"]
        assert (
            raw["resolutionSource"].endswith("btc-usd-twap-60s-streams")
            and raw["feeSchedule"]["rate"] == 0.07
        )
        slug = r["slug"]
        op[slug] = r["start_sec"] * 1000
        for i, token in enumerate(r["token_ids"]):
            tokens[token] = (slug, i)
        minimum[slug] = raw["orderMinSize"]
        if (
            r["resolved"]
            and r["outcome_prices"] in (["1", "0"], ["0", "1"])
            and raw.get("closedTime")
        ):
            release = int(datetime.fromisoformat(raw["closedTime"]).timestamp() * 1000)
            if release >= op[slug] + 300000:
                official[slug] = (
                    release,
                    "Up" if r["outcome_prices"][0] == "1" else "Down",
                )
        official.setdefault(slug, None)
        if r["strike_value"]:
            open_px[slug] = float(r["strike_value"]) / 1e18
    # The Gamma strike comes from the actual opening feed, which must already have arrived.
    opening_feed = {
        t: (rx, px)
        for t, rx, px in load_spot(next(ARCHIVE.rglob("*twap60s-prices*gz")), True)[1]
    }
    seen = defaultdict(list)
    for r in map(json.loads, gzip.open(get("book"), "rt")):
        if r["asset_id"] not in tokens:
            continue
        slug, i = tokens[r["asset_id"]]
        at = r["recv_ms"]
        source = r["event_ts_ms"]
        if not 0 <= op[slug] + 300000 - at <= 60_000:
            continue
        p = r["payload"]
        asks = [
            (float(l["price"]), float(l["size"]))
            for l in p["asks"]
            if float(l["size"]) > 0
        ]
        bids = [float(l["price"]) for l in p["bids"] if float(l["size"]) > 0]
        ask, size = min(asks, default=(1, 0.0))
        seen[slug].append(
            (at, i, Quote(ask, size, minimum[slug], source, at, max(bids, default=0)))
        )
    events = []
    for slug, frames in seen.items():
        opening = opening_feed.get(op[slug])
        if (
            not opening
            or not open_px.get(slug)
            or abs(opening[1] - open_px[slug]) > 0.01
        ):
            continue
        # Join the two latest token snapshots by observed time, inspect every three seconds.
        frames.sort(key=lambda x: x[0])
        idx = 0
        last = [None, None]
        for at in range(op[slug] + 243_000, op[slug] + 300000, 3000):
            while idx < len(frames) and frames[idx][0] <= at:
                _, i, q = frames[idx]
                last[i] = q
                idx += 1
            if all(last) and opening[0] <= at:
                events.append((at, slug, opening[1], last.copy()))
    return (
        events,
        op,
        official,
        0.07,
        load_spot(next(ARCHIVE.rglob("BTCUSD-prices-*.csv.gz")), True),
    )


def prepare(data):
    events, op, official, fee, feed = data
    enriched = []
    for at, slug, target, books in events:
        score = closing_score(feed, at, op[slug] + 300000, target)
        enriched.append((at, 1, slug, (books, score)))
    enriched.extend((v[0], 0, k, v[1]) for k, v in official.items() if v)
    return sorted(enriched, key=lambda v: (v[0], v[1], v[2])), op, fee


def account(data, z, cap, delay):
    events, op, rate = data
    cash = peak = 100.0
    dd = net = total_fees = 0.0
    seen = set()
    pending = {}
    held = {}
    counts = Counter()
    fills = []

    def unit_cost(p):
        return p * (1 + rate * (1 - p))

    for at, kind, slug, value in events:
        if kind == 0:
            if slug in pending:
                cash += pending.pop(slug)[-1]
                counts["timeout"] += 1
            if slug in held:
                decision, arrival, side, qty, paid, fee = held.pop(slug)
                payout = qty if side == value else 0
                cash += payout
                gain = payout - paid
                net += gain
                peak = max(peak, START + net)
                dd = max(dd, peak - START - net)
                fills.append(
                    {
                        "market": slug,
                        "signal_ms": decision,
                        "filled_ms": arrival,
                        "settled_ms": at,
                        "side": side,
                        "winner": value,
                        "quantity": qty,
                        "paid": paid,
                        "fee": fee,
                        "net": gain,
                    }
                )
            continue
        books, score = value
        # Markets do not overlap while the candidate may send orders in its final minute.
        for key, o in list(pending.items()):
            if at > min(o[0] + 10000, op[key] + 300000 - 1):
                cash += o[-1]
                del pending[key]
                counts["timeout"] += 1
        if slug in pending:
            decision, i, limit, qty, locked = pending[slug]
            q = books[i]
            if (
                at >= decision + delay
                and min(q.receipt, q.source) > decision + delay
                and q.fresh(at)
            ):
                pending.pop(slug)
                cash += locked
                if (
                    q.price <= limit
                    and q.size >= qty
                    and qty >= q.minimum
                    and qty * q.price >= 1
                ):
                    fee = round(qty * q.price * rate * (1 - q.price), 5)
                    paid = q.price * qty + fee
                    if paid <= locked + 1e-8:
                        cash -= paid
                        held[slug] = (decision, at, SIDES[i], qty, paid, fee)
                        total_fees += fee
                    else:
                        counts["cash_reject"] += 1
                else:
                    counts["limit_or_size"] += 1
        if (
            slug in seen
            or score is None
            or abs(score) < z
            or not all(q.fresh(at) for q in books)
        ):
            continue
        i = 0 if score > 0 else 1
        q = books[i]
        p = q.price
        if not 0.15 <= p <= cap:
            continue
        budget = min(cash, 10.0, max(5.0, q.minimum * unit_cost(p) + 0.00001))
        qty = math.floor((budget - 0.00001) / unit_cost(p) * 100) / 100
        if qty < q.minimum or qty > q.size or qty * p < 1:
            continue
        seen.add(slug)
        cash -= budget
        pending[slug] = (at, i, p, qty, budget)
        counts["intents"] += 1
    cash += sum(o[-1] for o in pending.values())
    counts["timeout"] += len(pending)
    assert abs(cash + sum(r[4] for r in held.values()) - 100 - net) < 1e-6
    return dict(
        fills=len(fills),
        wins=sum(r["net"] > 0 for r in fills),
        net=round(net, 5),
        fees=round(total_fees, 5),
        settled_dd=round(dd, 5),
        cash=round(cash, 5),
        open=len(held),
        open_cost=round(sum(r[4] for r in held.values()), 5),
        counts=dict(counts),
        records=fills,
    )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("stage", choices=["train", "test"])
    args = p.parse_args()
    ts = lambda d: int(
        datetime.fromisoformat(d).replace(tzinfo=timezone.utc).timestamp() * 1000
    )

    def run(data, configs):
        runs = []
        for z, cap in configs:
            outs = [account(data, z, cap, lat) for lat in (0, 2000)]
            runs.append({"z": z, "cap": cap, "scenarios": outs})
        return runs

    if args.stage == "train":
        sims = run(
            prepare(november((ts("2026-11-24"), ts("2026-11-27")))),
            [(z, c) for z in (2, 3) for c in (0.92, 0.97)],
        )
        valid = [r for r in sims if all(s["fills"] >= 10 for s in r["scenarios"])]
        best = (
            max(
                valid,
                key=lambda r: (
                    min(s["net"] for s in r["scenarios"]),
                    -max(s["settled_dd"] for s in r["scenarios"]),
                ),
            )
            if valid
            else None
        )
        result = dict(trials=sims, choice=(best["z"], best["cap"]) if best else None)
    else:
        choice = json.loads((HERE / "train.json").read_text())["choice"]
        if not choice:
            raise SystemExit("No eligible candidate")
        windows = {
            "holdout": (ts("2026-11-27"), ts("2026-11-29")),
            "nov27": (ts("2026-11-27"), ts("2026-11-28")),
            "nov28": (ts("2026-11-28"), ts("2026-11-29")),
        }
        result = {n: run(prepare(november(w)), [choice]) for n, w in windows.items()}
        result["oct18"] = run(prepare(october()), [choice])
    (HERE / (args.stage + ".json")).write_text(json.dumps(result, indent=2) + "\n")

    def display(d):
        if isinstance(d, dict):
            return {k: display(v) for k, v in d.items() if k != "records"}
        if isinstance(d, list):
            return [display(v) for v in d]
        return d

    print(json.dumps(display(result)))


if __name__ == "__main__":
    main()
