"""Replay an independently observed BTC spot impulse against real Up sell liquidity."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
from io import TextIOWrapper
import json
from pathlib import Path
import sys
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path[:0] = [
    str(HERE.parent / "breakout"),
    str(ROOT / "src"),
    str(ROOT / "reports/strategy-backtest-20261128/outcometick"),
]
from importlib.util import spec_from_file_location, module_from_spec
from split_account import load_markets, rows

spec = spec_from_file_location("pm_snapshots", HERE.parent / "breakout/study.py")
pm = module_from_spec(spec)
spec.loader.exec_module(pm)
S = 1_000_000
CACHE = ROOT / "data/backtest-cache/optimization-20261129/binance-1s"


def candles(day):
    path = CACHE / f"BTCUSDT-1s-{day}.zip"
    with ZipFile(path) as z, z.open(z.namelist()[0]) as f:
        bars = {}
        for row in csv.reader(TextIOWrapper(f)):
            opened, closed = int(row[0]), int(row[6])
            if closed - opened != S - 1:
                raise ValueError("Expected a 1-second bar with microsecond endpoints")
            bars[opened // S + 1] = float(row[4])
        return bars


def october():
    archive = ROOT / "data/backtest-cache/outcometick/polymarket-data-samples"
    d = "2026-10-18"
    t = int(datetime.fromisoformat(d + "T00:00:00+00:00").timestamp() * 1000)
    markets, tokens, settlements = load_markets(archive, d, t)
    settled = {
        slug: (a * 1000, "yes" if w == "Up" else "no") for a, slug, w in settlements
    }
    books = defaultdict(list)
    for r in rows(archive, d, "book"):
        m = tokens.get(r["asset_id"])
        if not m or r["asset_id"] != m["up"]:
            continue
        p = r["payload"]
        if p["market"] != m["condition"] or p["asset_id"] != m["up"]:
            raise ValueError("Wrong book")
        rx, ts = r["recv_ms"] * 1000, r["event_ts_ms"] * 1000
        if not m["start"] * S <= rx <= m["end"] * S:
            continue
        bids = [float(x["price"]) for x in p["bids"] if float(x["size"]) > 0]
        asks = [
            (float(x["price"]), float(x["size"]))
            for x in p["asks"]
            if float(x["size"]) > 0
        ]
        a, q = min(asks, default=(1.0, 0.0))
        books[m["slug"]].append((rx, ts, max(bids, default=0.0), a, q))
    return [
        (
            m["slug"],
            m["start"] * S,
            sorted(books[m["slug"]]),
            [],
            dict(
                minimum=m["min_size"], fee_schedule=dict(rate=m["fee_rate"], exponent=1)
            ),
            *settled.get(m["slug"], (None, None)),
        )
        for m in markets.values()
    ]


def intent(m, bars, impulse, quote_move, stress):
    slug, start, points, _, metadata, *_ = m
    if metadata.get("minimum", 1e9) > 5:
        return None
    fees = metadata.get("fee_schedule", {})
    if fees.get("exponent") != 1:
        return None
    times = [r[0] for r in points]
    for sec in range(start // S + 5, start // S + 266):
        # With a 500ms publication delay the most recent visible 1s close is sec-1.
        sealed = sec - 1
        if sealed not in bars or sealed - 2 not in bars:
            continue
        change = 10000 * (bars[sealed] / bars[sealed - 2] - 1)
        if change < impulse:
            continue
        now = sec * S
        i = bisect_right(times, now) - 1
        j = bisect_right(times, now - 2 * S) - 1
        if j < 0 or i == j:
            continue
        rx, source, bid, ask, qty = points[i]
        old_rx, old_ts, old_bid, old_ask, _ = points[j]
        if not (
            now - S <= min(rx, source) <= max(rx, source) <= now
            and now - 3 * S <= min(old_rx, old_ts) <= max(old_ts, old_rx) <= now - 2 * S
            and 0 < old_bid < old_ask < 1
            and 0.2 <= ask <= 0.8
            and 0 < ask - bid <= 0.0200001
            and qty >= 5
            and ask <= old_ask + quote_move + 1e-8
        ):
            continue
        cap = round(ask + 0.01, 6)
        due = now + (int(1.5 * S) if stress else S // 2)
        for k in range(bisect_left(times, due), len(points)):
            r, t, b, a, q = points[k]
            if r > due + 2 * S or r >= start + 300 * S:
                break
            if not (due < t <= r and r - t <= S):
                continue
            price = round(a + (0.01 if stress else 0), 6)
            filled = 0 < b < a <= price <= cap and q >= 5 and price * 5 >= 1
            if not filled:
                return (now, cap, None, None, None)
            fee = round(5 * price * fees["rate"] * (1 - price), 5)
            return (now, cap, r, price, fee)
        return (now, cap, None, None, None)
    return None


def run(wallet_data, impulse, move, stress):
    events = []
    for m, bars in wallet_data:
        order = intent(m, bars, impulse, move, stress)
        if order:
            events.append((order[0], 1, m[0], order))
        if m[-2] and m[-1] in ("yes", "no"):
            events.append((m[-2], 0, m[0], m[-1]))
    cash = peak = 100.0
    net = dd = fees = 0.0
    held = {}
    counts = Counter()
    trades = []
    days = defaultdict(float)
    for at, kind, slug, v in sorted(events):
        if kind:
            now, cap, rx, price, fee = v
            if cash < min(10, 5 * cap * 1.1):
                counts["budget"] += 1
                continue
            counts["intents"] += 1
            if rx is None:
                counts["no_fill"] += 1
                continue
            paid = 5 * price + fee
            cash -= paid
            fees += fee
            held[slug] = {
                "slug": slug,
                "signal_us": now,
                "arrival_us": rx,
                "price": price,
                "fee": fee,
                "paid": paid,
            }
        elif slug in held:
            trade = held.pop(slug)
            gain = (5 if v == "yes" else 0) - trade["paid"]
            cash += gain + trade["paid"]
            net += gain
            peak = max(peak, 100 + net)
            dd = max(dd, peak - 100 - net)
            date = (
                datetime.fromtimestamp(trade["signal_us"] / S, timezone.utc)
                .date()
                .isoformat()
            )
            days[date] += gain
            trades.append(dict(**trade, winner=v, pnl=gain))
    assert abs(cash + sum(r["paid"] for r in held.values()) - 100 - net) < 1e-6
    return dict(
        counts=dict(counts),
        settled=len(trades),
        wins=sum(r["winner"] == "yes" for r in trades),
        net=round(net, 5),
        fees=round(fees, 5),
        drawdown=round(dd, 5),
        open=len(held),
        cash=round(cash, 5),
        worst=round(cash - 100, 5),
        best=round(cash + 5 * len(held) - 100, 5),
        daily={d: round(v, 5) for d, v in days.items()},
        records=trades,
    )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("stage", choices=("train", "test", "october"))
    stage = p.parse_args().stage
    if stage == "train":
        param = [(i, j) for i in (1.5, 3.0) for j in (0, 0.01)]
        dates = ["2026-08-14"]
    else:
        best = json.loads((HERE / "train.json").read_text())["choice"]
        if best is None:
            raise SystemExit("No eligible development rule")
        param = [best]
        dates = (
            ["2026-10-18"]
            if stage == "october"
            else [f"2026-08-{d}" for d in range(15, 19)]
        )
    data = []
    for day in dates:
        bars = candles(day)
        markets = october() if stage == "october" else pm.day_data(day)
        data.extend((m, bars) for m in markets)
    trials = []
    for i, j in param:
        sims = [run(data, i, j, s) for s in (False, True)]
        trials.append(dict(impulse=i, allowed_move=j, scenarios=sims))
        print(
            i,
            j,
            [{k: v for k, v in s.items() if k != "records"} for s in sims],
            flush=True,
        )
    valid = [
        r
        for r in trials
        if all(s["settled"] >= 10 and s["worst"] > 0 for s in r["scenarios"])
    ]
    best = (
        max(
            valid,
            key=lambda r: (
                min(s["worst"] for s in r["scenarios"]),
                r["impulse"],
                -r["allowed_move"],
            ),
        )
        if valid
        else None
    )
    result = dict(trials=trials)
    if stage == "train":
        result["choice"] = [best["impulse"], best["allowed_move"]] if best else None
    (HERE / (stage + ".json")).write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
