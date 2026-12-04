"""Run the repository's actual SplitLedger on PMData L2 and same-token trades.

PYTHONPATH=src python ledger_replay.py DATA YYYY-MM-DD OUTPUT
DATA layout is the same as scripts/replay_split_queue.py plus per-market
gamma-settings-YYYY-MM-DD.json (archived /markets feeSchedule and orderMinSize).
"""

import argparse
import heapq
import json
from collections import Counter
from pathlib import Path

import numpy as np
import polars as pl
from numba import njit

from polybot2other.split_ledger import SCALE, SplitLedger


@njit
def sample_depth(polls, seen, source, types, side, price, qty, bid_offsets, bid_prices,
                 bid_sizes, ask_offsets, ask_prices, ask_sizes):
    """Replay absolute depth updates and resetting L2 snapshots by receipt time."""
    levels = np.zeros((2, 1001))
    frames = np.zeros((len(polls), 2, 1001))
    stamps = np.zeros((len(polls), 2), dtype=np.int64)
    i = last_exchange = last_receipt = 0
    initialized = False
    for j, poll in enumerate(polls):
        while i < len(seen) and seen[i] <= poll:
            if source[i] >= last_exchange:
                if types[i] == 1:
                    levels[:] = 0.0
                    for k in range(bid_offsets[i], bid_offsets[i + 1]):
                        levels[0, round(bid_prices[k] * 1000)] = bid_sizes[k]
                    for k in range(ask_offsets[i], ask_offsets[i + 1]):
                        levels[1, round(ask_prices[k] * 1000)] = ask_sizes[k]
                    initialized = True
                elif initialized and 0 < price[i] < 1:
                    levels[side[i], round(price[i] * 1000)] = qty[i]
                last_exchange = source[i]
                last_receipt = seen[i]
            i += 1
        if initialized:
            stamps[j, 0] = last_exchange
            stamps[j, 1] = last_receipt
            frames[j] = levels
    return frames, stamps


def depth_input(book, polls):
    table = book.to_arrow()
    flattened = []
    for side in ("bid", "ask"):
        prices = table[f"{side}_prices"].combine_chunks()
        sizes = table[f"{side}_sizes"].combine_chunks()
        flattened.extend((prices.offsets.to_numpy(), prices.values.to_numpy(), sizes.values.to_numpy()))
    return sample_depth(
        polls, book["local_timestamp"].dt.epoch("us").to_numpy(),
        book["timestamp"].dt.epoch("us").to_numpy(), (book["event_type"] == "book").to_numpy(),
        (book["pc_side"].fill_null("BUY") == "SELL").cast(pl.Int8).to_numpy(),
        book["pc_price"].fill_null(0).to_numpy(), book["pc_size"].fill_null(0).to_numpy(),
        *flattened,
    )


def visible_levels(sizes, reverse, queue_tick):
    # Recovery cannot sell more than 10 shares. Keep all levels required to
    # execute that quantity in 0.01 lots plus the original maker queue price.
    indexes = np.flatnonzero(sizes[1:1000] > 0) + 1
    if reverse:
        indexes = indexes[::-1]
    available = 0
    levels = []
    for idx in indexes:
        quantity = float(sizes[idx])
        levels.append((int(idx), quantity))
        available += int(quantity * 100 + 1e-8)
        if available >= 1000:
            break
    if sizes[queue_tick] > 0 and not any(i == queue_tick for i, _ in levels):
        levels.append((queue_tick, float(sizes[queue_tick])))
    return levels


class MarketFrames:
    def __init__(self, slug, depth, tape, settings):
        start = int(slug.rsplit("-", 1)[1])
        self.market = dict(slug=slug, start=start, end=start + 300, condition=slug, up="yes", down="no")
        self.settings = settings
        self.first = (start - 300) * 1000
        polls = (self.first + np.arange(200) * 3000) * 1000  # microseconds
        book = (depth.filter(pl.col("event_type").is_in(["book", "price_change"]))
                .sort("local_timestamp", maintain_order=True))
        self.frames, self.stamps = depth_input(book, polls)
        self.tape_available = tape is not None
        self.tape = []
        self.received = []
        if tape is not None:
            trades = (tape.filter((pl.col("side") == "BUY") & (pl.col("price") >= .80))
                      .sort("local_timestamp", maintain_order=True))
            for row in trades.select(pl.col("timestamp").dt.epoch("us"),
                                     pl.col("local_timestamp").dt.epoch("us"),
                                     "outcome", "price", "size").iter_rows():
                at, received, token, price, size = row
                self.received.append(received)
                self.tape.append(dict(at_ms=at//1000, token=token, price=price, size=size, side="BUY",
                                      key=f"{at}:{token}:{price}:{size}"))
        self.received = np.asarray(self.received)

    def tick(self, ledger, now):
        i = (now-self.first)//3000
        frame = self.frames[i]
        source, received = self.stamps[i] // 1000
        books = {}
        if now - 3000 <= source <= now and now - 3000 <= received <= now:
            bids = visible_levels(frame[0], True, 200)
            asks = visible_levels(frame[1], False, 800)
            # The market quote is normalized to Up. Derive the complementary
            # token book; the archive has no independent Down book identifiers.
            up = dict(bids=[(px/1000, q) for px, q in bids], asks=[(px/1000, q) for px, q in asks])
            down = dict(bids=[((1000-px)/1000, q) for px, q in asks],
                        asks=[((1000-px)/1000, q) for px, q in bids])
            for token, book in (("yes", up), ("no", down)):
                # 0.80 is valid on both 0.01 and 0.001 historical ticks.
                books[token] = dict(book, fee_rate=self.settings["fee_rate"], min_size=self.settings["minimum"],
                                    tick=self.settings["last_tick"], source_ms=int(source), received_ms=int(received))
        start, end = self.received.searchsorted([(now-30_000)*1000, now*1000], side="right")
        ledger.process(self.market, books, self.tape[start:end] if self.tape_available else None, None, now)


def run(data, day, limit):
    settings = json.loads((data/f"gamma-settings-{day}.json").read_text())
    meta = (pl.read_parquet(data/"markets.parquet")
            .filter(pl.col("start_time").dt.strftime("%Y-%m-%d") == day).sort("start_time"))
    if limit:
        meta = meta.head(limit)
    depth = pl.scan_parquet(data/"l2"/f"date={day}"/"part-0.parquet")
    tapes = pl.read_parquet(data/"trades"/f"date={day}"/"part-0.parquet").partition_by("market_slug", as_dict=True)
    slugs = meta["market_slug"].to_list()
    start = int(slugs[0].rsplit("-", 1)[1]) * 1000 - 300_000
    ledger = SplitLedger(":memory:", start_ms=start)
    ledger.set_paper_limit(10)
    ends = [(t, s, w) for t, s, w in meta.select(pl.col("resolved_received_at").dt.epoch("ms"),
             "market_slug", "winning_outcome").iter_rows() if t is not None and w in ("yes", "no")]
    heapq.heapify(ends)
    def settle(now):
        while ends and ends[0][0] <= now:
            at, slug, winner = heapq.heappop(ends)
            ledger.settle(slug, "Up" if winner == "yes" else "Down", at)

    active = None
    for index in range(len(slugs)+1):
        upcoming = None
        if index < len(slugs):
            slug = slugs[index]
            market_depth = depth.filter(pl.col("market_slug") == slug).collect()
            upcoming = MarketFrames(slug, market_depth, tapes.get((slug,)), settings[slug])
        for now in range(start + index*300_000, start+(index+1)*300_000, 3000):
            settle(now)
            if active:
                active.tick(ledger, now)
            if upcoming:
                upcoming.tick(ledger, now)
        active = upcoming
    settle(float("inf"))
    db = ledger.db
    rows = [dict(r) for r in db.execute("SELECT slug,pnl,fees,fills,settled_ms FROM results WHERE arm='split' ORDER BY settled_ms,slug")]
    account = next(a for a in ledger.snapshot(now+3_600_000)["accounts"] if a["id"] == "split")
    open_rows = list(db.execute("SELECT slug,side,qty FROM holdings WHERE arm='split' AND slug IN (SELECT slug FROM markets WHERE winner IS NULL)"))
    by_slug = {}
    for slug, side, qty in open_rows:
        by_slug.setdefault(slug, {"Up":0, "Down":0})[side] = qty
    bounds = [round(account["cash"] + sum(fn(s.values())/SCALE for s in by_slug.values()), 6) for fn in (min, max)]
    skips = Counter(r[0] for r in db.execute("SELECT reason FROM log WHERE action='SKIP' AND arm='split'"))
    output = dict(day_utc=day, markets=len(slugs), official_results=meta["winning_outcome"].drop_nulls().len(),
                  first_seed=100, per_market_cap=10, poll_seconds=3,
                  method="Production SplitLedger.process and settle, synchronized receipts, direct token trades, equivalent Down depth derived from Up L2; historical Gamma feeSchedule; no maker rebate.",
                  gamma_fee_rates=sorted({settings[s]["fee_rate"] for s in slugs}),
                  order_minimums=sorted({settings[s]["minimum"] for s in slugs}),
                  splits=db.execute("SELECT count(*) FROM log WHERE action='SPLIT'").fetchone()[0],
                  recovery_sales=db.execute("SELECT count(*) FROM log WHERE action='SELL' AND reason LIKE '撤单后的新鲜买盘%'").fetchone()[0],
                  settled_fees=sum(r["fees"] for r in rows)/SCALE,
                  total_fees=db.execute("SELECT COALESCE(SUM(fee),0) FROM log WHERE arm='split'").fetchone()[0]/SCALE,
                  official_settled_pnl=account["settled_pnl"], cash=account["cash"],
                  officially_settled_tickets=len(rows), unresolved_tickets=len(by_slug), terminal_equity_bounds=bounds,
                  realized_settlement_max_drawdown=account["settled_drawdown"],
                  skip_counts=dict(skips), rows=rows)
    ledger.close()
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    parser.add_argument("day")
    parser.add_argument("output", type=Path)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    result = run(args.data, args.day, args.limit)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print({k:v for k,v in result.items() if k not in ("skip_counts", "rows")})
