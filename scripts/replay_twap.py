"""Replay the frozen BTC five-minute top-of-book and Chainlink archives.

Run from the repository with PYTHONPATH=src python3.11 scripts/replay_twap.py.
Prices, books and official resolutions become available at their recorded receipt time.
"""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from contextlib import closing
import csv
from datetime import datetime
import gzip
import hashlib
import json
import math
from pathlib import Path
from zoneinfo import ZoneInfo

from polybot2other.split_direction import MAX_AGE_MS
from polybot2other.twap_feed import MINUTE, SIGMA_CHANGES, forecast
from polybot2other.twap_ledger import SCALE, TwapLedger

if __package__:
    from .twap_attribution import summarize as attribute_trades
else:
    from twap_attribution import summarize as attribute_trades

ROOT = Path(__file__).resolve().parents[1]
BOOKS = ROOT / "reports/strategy-backtest-20261128/btc/direction-input.jsonl.gz"
SPOT = ROOT / "reports/strategy-optimization-20261129/direction/spot.csv.gz"
FLAGS = SPOT.with_name("twap-spot-snapshot-ms.csv.gz")
BEIJING = ZoneInfo("Asia/Shanghai")
FEE_RATE = 0.05


def load_events(path):
    markets = {}
    events = []
    with gzip.open(path, "rt") as handle:
        for line in handle:
            kind, slug, *fields = json.loads(line)
            if kind == "m":
                start, end, condition, up, down, winner, receipt = fields
                if slug != f"btc-updown-5m-{start}" or end != start + 300 or slug in markets:
                    raise ValueError(f"Invalid BTC market metadata: {slug}")
                markets[slug] = dict(slug=slug, start=start, end=end, condition=condition, up=up, down=down)
                if winner is not None:
                    if winner not in ("Up", "Down", "Void") or receipt < end:
                        raise ValueError(f"Invalid historical settlement: {slug}")
                    events.append((math.ceil(receipt * 1000), 1, slug, winner))
            elif kind == "q":
                at, target, _, _, _, _, pair = fields
                events.append((at, 0, slug, (target, pair)))
            else:
                raise ValueError(f"Unexpected archive row {kind}")
    events.sort(key=lambda event: event[:3])
    return markets, events


def load_spot(path, snapshot_file):
    opener = gzip.open if snapshot_file.suffix == ".gz" else open
    with opener(snapshot_file, "rt") as handle:
        flags = {int(line.strip()) for line in handle if line.strip()}
    times, ticks = [], []
    with gzip.open(path, "rt") as handle:
        for source, received, price in csv.reader(handle):
            source = int(source)
            if times and times[-1] >= source:
                raise ValueError("Spot archive must have a unique increasing source timestamp")
            times.append(source)
            ticks.append((source, float(price), float(received), source in flags))
    if not flags.issubset(times):
        raise ValueError("Snapshot flags do not match the spot archive")
    return times, ticks


def book_from_row(row):
    bid, bids, ask, asks, minimum, source, received, tick = row
    return dict(bids=[(bid, bids)], asks=[(ask, asks)], min_size=minimum, source_ms=source,
                received_ms=received, tick=tick, fee_rate=FEE_RATE)


def local_time(ms):
    return datetime.fromtimestamp(ms / 1000, BEIJING).strftime("%Y-%m-%d %H:%M")


def entry_comparison(ledger, events):
    # Price and size are fixed by each actual entry. Resolutions are only used for scoring.
    outcomes = {slug: (winner, at) for at, kind, slug, winner in events if kind == 1}
    actual = Counter()
    for row in ledger.db.execute("SELECT slug,sum(pnl) AS pnl FROM trades WHERE pnl IS NOT NULL GROUP BY slug"):
        actual[row["slug"]] = row["pnl"]
    by_day = defaultdict(Counter)
    cash_flows = []
    for row in ledger.db.execute("SELECT slug,at_ms,side,qty,gross,fee FROM trades WHERE action='BUY' ORDER BY id"):
        slug = row["slug"]
        day = by_day[local_time(row["at_ms"])[:10]]
        day["entries"] += 1
        day["realized"] += actual[slug]
        entry_cost = row["gross"] + row["fee"]
        cash_flows.append((row["at_ms"], -entry_cost))
        if slug not in outcomes:
            continue
        winner, at = outcomes[slug]
        if winner == "Void":
            payout = row["qty"] // 2
        else:
            payout = row["qty"] if winner == row["side"] else 0
        cash_flows.append((at, payout))
        day["comparable"] += 1
        day["actual_comparable"] += actual[slug]
        day["hold"] += payout - entry_cost

    def summary(totals):
        return dict(entries=totals["entries"], comparable=totals["comparable"],
                    missing_official=totals["entries"]-totals["comparable"],
                    realized=totals["realized"]/SCALE, actual_comparable=totals["actual_comparable"]/SCALE,
                    hold=totals["hold"]/SCALE, difference=(totals["actual_comparable"]-totals["hold"])/SCALE)

    total = Counter()
    for value in by_day.values():
        total.update(value)
    balance = low = 0
    for _, flow in sorted(cash_flows):
        balance += flow
        low = min(low, balance)
    return {**summary(total), "minimum_capital_to_match": -low/SCALE}, [
        {"date": date, **summary(day)} for date, day in sorted(by_day.items())]


def export_trades(ledger, events, path):
    winners = {slug: winner for _, kind, slug, winner in events if kind == 1}
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        out = csv.writer(handle)
        out.writerow(["市场", "模拟成交时间（北京）", "动作", "方向", "份额", "成交或兑付均价（美元）",
                      "成交或兑付金额（美元）", "手续费（美元）", "已实现盈亏（美元）",
                      "模型涨概率", "首次信号时间戳（毫秒）", "盘口源时间戳（毫秒）", "最终官方方向"])
        for row in ledger.db.execute("SELECT * FROM trades ORDER BY at_ms,id"):
            stamp = datetime.fromtimestamp(row["at_ms"]/1000, BEIJING).isoformat(timespec="milliseconds")
            out.writerow([row["slug"], stamp, row["action"], row["side"], row["qty"]/SCALE,
                          row["gross"]/row["qty"], row["gross"]/SCALE, row["fee"]/SCALE,
                          row["pnl"]/SCALE if row["pnl"] is not None else None, row["p_up"],
                          row["intent_ms"], row["source_ms"], winners.get(row["slug"])])


def replay(quotes_path, spot_path, snapshot_file, trades_csv=None):
    markets, events = load_events(quotes_path)
    times, ticks = load_spot(spot_path, snapshot_file)
    priced, modeled = set(), set()
    quote_frames = model_frames = resolutions = 0
    first_quote = last_quote = None
    with closing(TwapLedger(":memory:")) as ledger:
        for at, kind, slug, payload in events:
            market = markets[slug]
            if kind == 1:
                ledger.settle(market, payload, at)
                resolutions += 1
                continue
            if not market["start"] * 1000 <= at < market["end"] * 1000:
                raise ValueError(f"Quote outside market: {slug}")
            target, pair = payload
            books = {market[side]: book_from_row(row) for side, row in zip(("up", "down"), pair, strict=True)}
            if any(book["source_ms"] > at or book["received_ms"] > at for book in books.values()):
                raise ValueError("Quote includes future data")
            first_quote = at if first_quote is None else first_quote
            last_quote = at
            priced.add(slug)
            quote_frames += 1
            # forecast itself filters both source and receipt clocks and checks coverage.
            low = bisect_left(times, at - (SIGMA_CHANGES + 1) * MINUTE - 2 * MAX_AGE_MS)
            high = bisect_right(times, at)
            model = forecast(target, market["end"], at, ticks[low:high])
            if "p_up" in model:
                modeled.add(slug)
                model_frames += 1
            ledger.observe(market, books, model, at)

        snapshot = ledger.snapshot(events[-1][0])
        comparison, daily = entry_comparison(ledger, events)
        attribution = attribute_trades(ledger.db, {slug: winner for _, kind, slug, winner in events if kind == 1})
        if trades_csv is not None:
            export_trades(ledger, events, trades_csv)
        account = snapshot["account"]
        peak = realized = max_drawdown = turnover = 0
        for trade in ledger.db.execute("SELECT action,pnl,gross FROM trades ORDER BY at_ms,id"):
            realized += trade["pnl"] or 0
            peak = max(peak, realized)
            max_drawdown = max(max_drawdown, peak - realized)
            if trade["action"] in ("BUY", "SELL"):
                turnover += trade["gross"]
        if abs(account["cash"] + account["basis"] - account["initial"] - realized / SCALE) > 1 / SCALE:
            raise ValueError("Closing cash, open cost and realized profit do not reconcile")

    note = ("每 5 秒最多一组盘口，归档未覆盖收盘前最后 10 秒。仅使用当时已收到的行情，"
            "按原限价在后续新盘口复核，按可见份额成交。按 0.05 费率系数和成交价计算手续费。")
    return dict(from_date=local_time(first_quote), to_date=local_time(last_quote), timezone="Asia/Shanghai",
                markets=len(markets), priced_markets=len(priced), model_markets=len(modeled),
                quote_frames=quote_frames, model_frames=model_frames, official_receipts=resolutions,
                initial=account["initial"], buys=account["entries"], early_sells=account["early_exits"],
                settled=account["settlements"], realized=realized/SCALE, fees=account["fees"],
                max_realized_drawdown=max_drawdown/SCALE, turnover=turnover/SCALE,
                open_positions=len(snapshot["positions"]), open_cost=account["basis"], ending_cash=account["cash"],
                rules=snapshot["rules"], scenario=note, comparison=comparison, daily=daily, attribution=attribution,
                input_sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                              for p in (quotes_path, spot_path, snapshot_file) if p})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--books", type=Path, default=BOOKS)
    parser.add_argument("--spot", type=Path, default=SPOT)
    parser.add_argument("--snapshot-flags", type=Path, default=FLAGS, help="One snapshot source timestamp per line (plain or gzip)")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--trades-csv", type=Path, help="Export each fill and official settlement")
    args = parser.parse_args()
    result = json.dumps(replay(args.books, args.spot, args.snapshot_flags, args.trades_csv), ensure_ascii=False,
                        indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    else:
        print(result, end="")
