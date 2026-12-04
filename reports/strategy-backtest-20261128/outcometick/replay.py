"""Replay the 80-cent maker legs on an external archive, in OutcomeTick itself.

This deliberately tests an opening-time diagnostic, not the pre-open cash account.
Each sell of a minted token at .80 has the same terminal PnL as buying the
complement at .20. Using the complement lets the SDK model both resting legs.
There is no early recovery sale or bankroll-dependent resizing in this test.
"""

import argparse
import csv
from datetime import datetime, timezone
import json
from pathlib import Path

from outcometick import Order, Strategy
from outcometick.backtest import run


class ComplementOrders(Strategy):
    def on_market_open(self, ctx, market):
        self.start = market.open_ts_ms
        self.sent = False

    def on_book(self, ctx, event):
        if self.sent or not 0 <= ctx.now - self.start < 10_000:
            return None
        book = ctx.book()
        for side in ("UP", "DOWN"):
            bid, ask = book.best_bid(side), book.best(side)
            if (
                bid is None
                or ask is None
                or not 0 < bid < ask < 1
                or bid >= 0.80
                or ask <= 0.20
            ):
                return None
            times = book.quote_ts(side)
            if any(
                t is None or not 0 <= ctx.now - t <= 3_000
                for t in (times.bid, times.ask)
            ):
                return None
        self.sent = True
        ctx.log("paired-orders")
        return [
            Order(side=side, size=10, limit=0.20, tif="gtc", post_only=True)
            for side in ("UP", "DOWN")
        ]


def stats(rows):
    net = peak = drawdown = 0
    for row in rows:
        net += row["net_pnl"]
        peak = max(peak, net)
        drawdown = max(drawdown, peak - net)
    return {
        "markets": len(rows),
        "markets_filled": sum(r["entered"] for r in rows),
        "positive_markets": sum(r["net_pnl"] > 0 for r in rows),
        "negative_markets": sum(r["net_pnl"] < 0 for r in rows),
        "settled_net_usd": round(net, 4),
        "settled_max_drawdown_usd": round(drawdown, 4),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--day", default="2026-10-18")
    parser.add_argument("--workers", default=4, type=int)
    parser.add_argument("--latency", default=250, type=int)
    parser.add_argument("--output", type=Path, default=Path(__file__).parent)
    args = parser.parse_args()
    result = run(
        ComplementOrders,
        str(args.archive),
        workers=args.workers,
        assets=["BTC"],
        intervals=["5m"],
        days=[args.day],
        datasets=["book", "bbo", "trades", "settlement"],
        latency_ms=args.latency,
    )
    midnight = (
        datetime.fromisoformat(args.day).replace(tzinfo=timezone.utc).timestamp() * 1000
    )
    rows = sorted(
        (
            r
            for r in result.markets
            if midnight <= r["open_ts_ms"] < midnight + 86_400_000
        ),
        key=lambda r: r["open_ts_ms"],
    )
    half = midnight + 43_200_000
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    with (output / f"markets-{args.latency}ms.csv").open("w") as f:
        writer = csv.DictWriter(f, fieldnames=list(result.markets[0]))
        writer.writeheader()
        writer.writerows(rows)
    details = {
        "day_utc": args.day,
        "order_latency_ms": args.latency,
        "full_sdk_scope_including_boundary": {
            k: result.report.get(k) for k in ("scope", "coverage", "fee_model", "maker")
        },
        "all": stats(rows),
        "utc_00_12": stats([r for r in rows if r["open_ts_ms"] < half]),
        "utc_12_24": stats([r for r in rows if r["open_ts_ms"] >= half]),
        "boundary_markets_excluded": len(result.markets) - len(rows),
    }
    (output / f"summary-{args.latency}ms.json").write_text(
        json.dumps(details, indent=2) + "\n"
    )
    print(json.dumps({k: v for k, v in details.items() if not k.startswith("full_")}))


if __name__ == "__main__":
    main()
