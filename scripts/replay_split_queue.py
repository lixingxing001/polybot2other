"""Replay the fixed-size 80c maker orders in PMData's normalized BTC 5m book.

Run with Python 3.12 and pm-hftbacktest==1.0.12, polars and pyarrow. DATA must
contain the source markets.parquet and the original l2/date=DAY/part-0.parquet
and trades/date=DAY/part-0.parquet from the pinned dataset below. This is an
execution diagnostic: each round starts with ten complete sets, independently.
"""

import argparse
import heapq
import json
from collections import Counter
from importlib.metadata import version
from pathlib import Path

import numpy as np
import polars as pl
from hftbacktest import BacktestAssetPoly, GTX, LIMIT, ROIVectorMarketDepthBacktest, polymarket_to_hbt
from numba import njit

SOURCE = "https://huggingface.co/datasets/mileswangs/polymarket-btc-updown-5m-orderbook-tick-data/tree/92fb1141c220c54587ad0efbbf9963b442acd4e1"
SECOND = 1_000_000_000
ORDER_SHARES = 10.0


@njit
def replay_orders(hbt, entry_ns, open_ns, close_ns):
    # First advance initializes the engine clock from historical event times.
    if hbt.elapse(1) != 0:
        return False, 0.0, 0.0, 0.0, 0.0
    if hbt.current_timestamp < entry_ns:
        if hbt.elapse(entry_ns - hbt.current_timestamp) != 0:
            return False, 0.0, 0.0, 0.0, 0.0
    book = hbt.depth(0)
    if not (0 < book.best_bid < book.best_ask < 1 and book.best_bid < 0.8 and book.best_ask > 0.2):
        return False, 0.0, 0.0, 0.0, 0.0
    if hbt.current_timestamp >= open_ns:
        return False, 0.0, 0.0, 0.0, 0.0
    ahead_up = book.ask_qty_at_tick(round(0.80 / book.tick_size))
    ahead_down = book.bid_qty_at_tick(round(0.20 / book.tick_size))
    hbt.submit_sell_order(0, 1, 0.80, ORDER_SHARES, GTX, LIMIT, False)
    # The engine maps a Down 80c ask to an Up 20c bid in one normalized book.
    hbt.submit_buy_order(0, 2, 0.20, ORDER_SHARES, GTX, LIMIT, False)
    rc = hbt.elapse(close_ns - 1 - hbt.current_timestamp)
    if rc != 0 and rc != 1:
        return -rc, 0.0, 0.0, 0.0, 0.0
    sold = np.zeros(2)
    for i in range(2):
        order = hbt.orders(0).get(i + 1)
        if order is not None and (order.status == 3 or order.status == 5):
            sold[i] = order.qty - order.leaves_qty
    return True, sold[0], sold[1], ahead_up, ahead_down


def replay_market(l2, trades, slug, winner, latency_ns):
    start = int(slug.rsplit("-", 1)[1]) * SECOND
    end = start + 300 * SECOND
    row = {"market": slug, "official_winner": winner}
    # Prevent post-expiry updates or the converter's synthetic settlement book
    # from interacting with resting orders. Outcomes enter only the final ledger.
    rx = pl.col("local_timestamp").dt.epoch("ns")
    ex = pl.col("timestamp").dt.epoch("ns")
    tradable = (rx < end) & (ex < end)
    l2 = l2.filter(tradable & pl.col("event_type").is_in(["book", "price_change"]))
    trades = trades.filter(tradable)
    snapshot = l2.filter(
        (pl.col("event_type") == "book") & (rx >= start - 300 * SECOND)
        & (rx < start) & ((rx - ex).is_between(-SECOND // 2, 3 * SECOND))
        & (pl.col("bid_prices").list.len() > 0) & (pl.col("ask_prices").list.len() > 0)
    ).select(rx.alias("rx"), ex.alias("ex")).sort("rx")
    if snapshot.is_empty():
        return dict(row, status="missing_fresh_preopen_snapshot")
    first_rx = snapshot.row(0)[0]
    poll = 3 * SECOND
    # At each poll use the last update actually received; retain its exchange
    # timestamp for the freshness check. Require the initial full snapshot.
    ticks = (l2.filter((rx >= first_rx) & (rx < start))
             .sort("local_timestamp")
             .select((((rx + poll - 1) // poll) * poll).alias("poll_ns"), ex.alias("source_ns"),
                     pl.coalesce("best_bid", pl.col("bid_prices").list.first()).alias("bid"),
                     pl.coalesce("best_ask", pl.col("ask_prices").list.first()).alias("ask"))
             .group_by("poll_ns", maintain_order=True).last()
             .filter((pl.col("poll_ns") < start)
                     & (pl.col("poll_ns") - pl.col("source_ns")).is_between(-SECOND // 2, 3 * SECOND)
                     & (pl.col("bid") > 0) & (pl.col("ask") < 1)
                     & (pl.col("bid") < pl.col("ask")) & (pl.col("bid") < 0.80) & (pl.col("ask") > 0.20)))
    if ticks.is_empty():
        return dict(row, status="no_fresh_tradable_preopen_poll")
    entry = ticks.row(0)[0]
    if trades.is_empty():
        return dict(row, status="missing_trade_stream")
    events = polymarket_to_hbt(l2, trade_df=trades)
    asset = (BacktestAssetPoly().data(events).risk_adverse_queue_model()
             .partial_fill_exchange().constant_order_latency(latency_ns, latency_ns)
             .binary_fee_model(maker_fee_rate=0.0, taker_fee_rate=0.0))
    engine = ROIVectorMarketDepthBacktest([asset])
    try:
        posted, up, down, ahead_up, ahead_down = replay_orders(engine, entry, start, end)
    finally:
        engine.close()
    if posted < 0:
        return dict(row, status=f"framework_error_{-posted}")
    if not posted:
        return dict(row, status="no_valid_post_at_first_poll")
    row.update(status="posted", posted_ns=entry, sell_up_qty=round(up, 6), sell_down_proxy_qty=round(down, 6))
    # Independent check of the live ledger's narrower maker-evidence rule:
    # only same-token aggressive buys can use up our 80c queue. A print above
    # 80c clears prior queue but can fill no more than its own traded quantity.
    ahead = {"yes": ahead_up, "no": ahead_down}
    direct_fills = {"yes": 0.0, "no": 0.0}
    prints = trades.filter((ex > entry + latency_ns) & (pl.col("side") == "BUY")
                           & (pl.col("price") >= 0.80) & (pl.col("price") < 1)).sort("timestamp")
    for outcome, price, qty in prints.select("outcome", "price", "size").iter_rows():
        if outcome not in ahead or qty <= 0:
            continue
        if price > 0.8:
            ahead[outcome] = 0.0
        before = min(qty, ahead[outcome])
        ahead[outcome] -= before
        direct_fills[outcome] = min(ORDER_SHARES, direct_fills[outcome] + qty - before)
    row["same_token_up_qty"] = round(direct_fills["yes"], 6)
    row["same_token_down_qty"] = round(direct_fills["no"], 6)
    if winner in ("yes", "no"):
        redeem = ORDER_SHARES - (up if winner == "yes" else down)
        row["independent_round_pnl"] = round(0.80 * (up + down) + redeem - ORDER_SHARES, 6)
        direct = 0.80 * sum(direct_fills.values()) - direct_fills[winner]
        row["same_token_round_pnl"] = round(direct, 6)
    return row


def cash_limited(rows, sales_keys):
    """A fixed-size portfolio that reserves the whole ticket until official release."""
    cash = peak = 100.0
    realized = drawdown = 0.0
    scheduled = []
    pending_bounds = []
    entered = skipped = 0

    def release(now):
        nonlocal cash, realized, peak, drawdown
        while scheduled and scheduled[0][0] <= now:
            _, _, proceeds = heapq.heappop(scheduled)
            cash += proceeds
            realized += proceeds - ORDER_SHARES
            peak = max(peak, 100 + realized)
            drawdown = max(drawdown, peak - (100 + realized))

    for row in sorted((r for r in rows if r["status"] == "posted"), key=lambda r: r["posted_ns"]):
        release(row["posted_ns"])
        if cash + 1e-9 < ORDER_SHARES:
            skipped += 1
            continue
        cash -= ORDER_SHARES
        entered += 1
        up, down = (row[key] for key in sales_keys)
        sales = 0.80 * (up + down)
        receipts = [sales + ORDER_SHARES - up, sales + ORDER_SHARES - down]
        if row["official_winner"] not in ("yes", "no") or row["resolved_received_ns"] is None:
            pending_bounds.append((min(receipts), max(receipts)))
        else:
            receipt = receipts[0] if row["official_winner"] == "yes" else receipts[1]
            heapq.heappush(scheduled, (row["resolved_received_ns"], row["market"], receipt))
    release(float("inf"))
    return {
        "starting_cash": 100.0, "fixed_ticket": ORDER_SHARES,
        "entered": entered, "skipped_insufficient_cash": skipped,
        "unreleased_tickets": len(pending_bounds), "realized_pnl": round(realized, 6),
        "cash_after_recorded_settlements": round(cash, 6),
        "realized_only_max_drawdown": round(drawdown, 6),
        "final_equity_bounds": [round(cash + sum(bound[i] for bound in pending_bounds), 6)
                                for i in (0, 1)],
    }


def run(data, day, latency_ms, limit=None):
    markets = pl.read_parquet(data / "markets.parquet").filter(
        pl.col("start_time").dt.strftime("%Y-%m-%d") == day
    ).sort("start_time")
    if limit is not None:
        markets = markets.head(limit)
    book_path = data / "l2" / f"date={day}" / "part-0.parquet"
    trade_path = data / "trades" / f"date={day}" / "part-0.parquet"
    trades = pl.read_parquet(trade_path).partition_by("market_slug", as_dict=True)
    rows = []
    for m in markets.iter_rows(named=True):
        slug = m["market_slug"]
        book = pl.scan_parquet(book_path).filter(pl.col("market_slug") == slug).collect()
        tape = trades.get((slug,))
        if tape is None:
            rows.append({"market": slug, "official_winner": m["winning_outcome"], "status": "missing_trade_stream"})
        else:
            rows.append(replay_market(book, tape, slug, m["winning_outcome"], latency_ms * 1_000_000))
    resolution = dict(markets.select("market_slug", pl.col("resolved_received_at").dt.epoch("ns")).iter_rows())
    for row in rows:
        row["resolved_received_ns"] = resolution[row["market"]]
    posted = [r for r in rows if r["status"] == "posted"]
    pnl = [r["independent_round_pnl"] for r in posted if "independent_round_pnl" in r]
    return {
        "framework_version": version("pm-hftbacktest"), "source": SOURCE, "day_utc": day,
        "one_way_latency_ms": latency_ms, "lot_per_leg": ORDER_SHARES,
        "policy": "first fresh pre-open snapshot checked on a 3s grid; 80c post-only; risk-adverse queue; partial fills; no rebate",
        "scope": "Normalized single book. Fixed ten sets per market; modeled fills. Portfolio variant with $100 reserves each full ticket until observed official settlement; unresolved claims yield terminal equity bounds. No budget scaling or early cost recovery.",
        "normalized_book_portfolio": cash_limited(rows, ("sell_up_qty", "sell_down_proxy_qty")),
        "same_token_portfolio": cash_limited(rows, ("same_token_up_qty", "same_token_down_qty")),
        "markets": len(rows), "official_outcomes": sum(r["official_winner"] is not None for r in rows),
        "status_counts": dict(Counter(r["status"] for r in rows)),
        "both_legs_fully_sold": sum(r["sell_up_qty"] == r["sell_down_proxy_qty"] == ORDER_SHARES for r in posted),
        "one_leg_only_filled": sum((r["sell_up_qty"] > 0) != (r["sell_down_proxy_qty"] > 0) for r in posted),
        "zero_fills": sum(r["sell_up_qty"] + r["sell_down_proxy_qty"] == 0 for r in posted),
        "same_token_both_legs_fully_sold": sum(r["same_token_up_qty"] == r["same_token_down_qty"] == ORDER_SHARES for r in posted),
        "same_token_mean_pnl_per_labeled_10_dollar_round": round(sum(r.get("same_token_round_pnl", 0.0) for r in posted) / len(pnl), 6) if pnl else None,
        "labeled_posted_rounds": len(pnl),
        "mean_pnl_per_labeled_10_dollar_round": round(sum(pnl) / len(pnl), 6) if pnl else None,
        "rows": rows,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    parser.add_argument("day")
    parser.add_argument("output", type=Path)
    parser.add_argument("--latency-ms", type=int, default=250)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    if args.latency_ms < 0 or (args.limit is not None and args.limit < 1):
        parser.error("latency must be nonnegative and limit positive")
    result = run(args.data, args.day, args.latency_ms, args.limit)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({k: v for k, v in result.items() if k != "rows"}, indent=2))
