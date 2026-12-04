"""Buy persistent bid support confirmed by genuine same-token aggressive buys."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
from datetime import timezone
import json
from pathlib import Path
import polars as pl

HERE = Path(__file__).resolve().parent
CACHE = HERE.parents[2] / "data/backtest-cache/pmdata/92fb114"
S = 1_000_000


def day_data(day):
    root = CACHE
    market = "market_slug"
    slug_start = pl.col(market).str.split("-").list.last().cast(pl.Int64) * S
    src = pl.col("timestamp").dt.epoch("us")
    rx = pl.col("local_timestamp").dt.epoch("us")
    f = pl.scan_parquet(root / f"l2/date={day}/part-0.parquet")
    books = (
        f.filter(
            (pl.col("event_type") == "book")
            & rx.is_between(slug_start, slug_start + 300 * S - 1)
        )
        .select(
            market,
            rx.alias("rx"),
            src.alias("src"),
            pl.col("bid_prices").list.max().alias("bid"),
            pl.col("ask_prices").list.min().alias("ask"),
            pl.col("ask_prices").list.first().alias("first_ask"),
            pl.col("ask_sizes").list.first().alias("qty"),
        )
        .collect(engine="streaming")
        .sort("rx")
        .partition_by(market, as_dict=True)
    )
    trades = (
        pl.scan_parquet(root / f"trades/date={day}/part-0.parquet")
        .filter(
            (pl.col("outcome") == "yes")
            & (pl.col("side") == "BUY")
            & (pl.col("price") >= 0.8)
        )
        .select(market, rx.alias("rx"), src.alias("src"), "price", "size")
        .collect()
        .sort("rx")
        .unique(subset=[market, "src", "price", "size"], maintain_order=True)
        .partition_by(market, as_dict=True)
    )
    terms = json.loads((root / f"gamma-settings-{day}.json").read_text())
    meta = pl.read_parquet(root / "markets.parquet").filter(
        pl.col("start_time").dt.strftime("%Y-%m-%d") == day
    )
    markets = []
    for slug, start, release, result in meta.select(
        market, "start_time", "resolved_received_at", "winning_outcome"
    ).iter_rows():
        book = books.get((slug,))
        tape = trades.get((slug,))
        points = []
        if book is not None:
            for r, ts, bid, ask, first, q in book.select(
                "rx", "src", "bid", "ask", "first_ask", "qty"
            ).iter_rows():
                # Never infer the quantity of the best ask from an unsorted ladder.
                if ask != first and ask is not None:
                    raise ValueError("Unsorted sell ladder")
                points.append((r, ts, bid or 0, ask or 1, q or 0))
        prints = (
            []
            if tape is None
            else list(tape.select("rx", "src", "price", "size").iter_rows())
        )
        settings = terms.get(slug, {})
        release = (
            round(release.replace(tzinfo=timezone.utc).timestamp() * S)
            if release is not None
            else None
        )
        markets.append(
            (
                slug,
                round(start.timestamp() * S),
                points,
                prints,
                settings,
                release,
                result,
            )
        )
    return markets


def ticket(m, c, stress):
    slug, start, b, prints, settings, _, _ = m
    if float(settings.get("minimum", 1e9)) > 5:
        return None
    fees = settings.get("fee_schedule", {})
    if not fees or fees["exponent"] != 1:
        return None
    rate = fees["rate"]
    times = [r[0] for r in b]
    tape_times = [r[0] for r in prints]
    for idx, (now, ts, bid, ask, size) in enumerate(b):
        if (
            start + 290 * S < now
            or bid < c
            or ask > c + 0.0500001
            or ask - bid > 0.0200001
            or not (0 < bid < ask < 1 and 0 <= now - ts <= S and size >= 5)
        ):
            continue
        j = bisect_right(times, now - S) - 1
        if j < 0:
            continue
        rx, prev, pbid, pask, _ = b[j]
        if rx < now - 3 * S or not (0 <= rx - prev <= S and c <= pbid < pask < 1):
            continue
        lo = bisect_left(tape_times, now - 5 * S)
        hi = bisect_right(tape_times, now)
        bought = sum(
            q for r, t, p, q in prints[lo:hi] if now - 5 * S <= t <= now and p >= c
        )
        if bought < 5:
            continue
        cap = round(ask + 0.01, 6)
        due = now + (3 if stress else 1) * S
        for r, t, b2, a2, q2 in b[bisect_left(times, due) :]:
            if r > min(due + 3 * S, start + 300 * S - 1):
                break
            if t <= due or not 0 <= r - t <= S:
                continue
            px = round(a2 + (0.01 if stress else 0), 6)
            if not (0 < b2 < a2 <= px <= cap and q2 >= 5):
                return (now, cap, None, None, None)
            fee = round(5 * px * rate * (1 - px), 5)
            return (now, cap, r, px, fee)
        return (now, cap, None, None, None)
    return None


def replay(markets, c, stress):
    result_events = []
    for m in markets:
        slug, _, _, _, _, published, outcome = m
        order = ticket(m, c, stress)
        if order:
            result_events.append((order[0], 1, slug, order))
        if published and outcome in ("yes", "no"):
            result_events.append((published, 0, slug, outcome))
    positions = {}
    counts = Counter()
    cash = peak = 100.0
    net = dd = fees = 0.0
    fills = []
    for stamp, kind, slug, v in sorted(result_events):
        if kind:
            now, cap, rx, px, fee = v
            if cash < 5 * cap * 1.1 or 5 * cap * 1.1 > 10:
                counts["cash"] += 1
                continue
            counts["orders"] += 1
            if rx is None:
                counts["no_fill"] += 1
                continue
            spent = 5 * px + fee
            cash -= spent
            fees += fee
            positions[slug] = (now, rx, px, spent)
        elif slug in positions:
            now, rx, px, spent = positions.pop(slug)
            received = 5 if v == "yes" else 0
            cash += received
            net += received - spent
            peak = max(peak, 100 + net)
            dd = max(dd, peak - 100 - net)
            fills.append(
                dict(
                    slug=slug,
                    signal_us=now,
                    fill_us=rx,
                    price=px,
                    paid=spent,
                    winner=v,
                    net=received - spent,
                )
            )
    assert abs(cash + sum(r[-1] for r in positions.values()) - 100 - net) < 1e-6
    return dict(
        cash=round(cash, 5),
        net=round(net, 5),
        settled_dd=round(dd, 5),
        fees=round(fees, 5),
        counts=dict(counts),
        settled=len(fills),
        wins=sum(r["winner"] == "yes" for r in fills),
        open=len(positions),
        worst=round(cash - 100, 5),
        best=round(cash - 100 + 5 * len(positions), 5),
        records=fills,
    )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("stage", choices=("train", "test"))
    stage = p.parse_args().stage
    dev = stage == "train"
    levels = (
        [0.8, 0.9] if dev else [json.loads((HERE / "train.json").read_text())["choice"]]
    )
    if levels == [None]:
        raise SystemExit("No eligible development rule")
    dates = ["2026-08-14"] if dev else [f"2026-08-{d}" for d in (15, 16, 17, 18)]
    markets = [m for day in dates for m in day_data(day)]
    table = {str(c): [replay(markets, c, s) for s in (False, True)] for c in levels}
    eligible = [
        c
        for c in levels
        if all(s["settled"] >= 10 and s["worst"] > 0 for s in table[str(c)])
    ]
    best = (
        max(eligible, key=lambda c: min(s["worst"] for s in table[str(c)]))
        if eligible
        else None
    )
    (HERE / (stage + ".json")).write_text(
        json.dumps(dict(choice=best, trials=table), indent=2) + "\n"
    )
    for c, r in table.items():
        print(c, [{k: v for k, v in s.items() if k != "records"} for s in r])


if __name__ == "__main__":
    main()
