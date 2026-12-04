"""Independent October check of the August rule on two native OutcomeTick token books."""

from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path[:0] = [
    str(ROOT / "src"),
    str(ROOT / "reports/strategy-backtest-20261128/outcometick"),
]
from split_account import rows, load_markets

DAY = "2026-10-18"
ARCHIVE = ROOT / "data/backtest-cache/outcometick/polymarket-data-samples"


def market_tape():
    start = int(datetime.fromisoformat(DAY + "T00:00:00+00:00").timestamp() * 1000)
    markets, tokens, settlements = load_markets(ARCHIVE, DAY, start)
    observations = defaultdict(list)
    prints = defaultdict(dict)
    for kind in ("best_bid_ask", "last_trade_price"):
        for r in rows(ARCHIVE, DAY, kind):
            token, rx, ts = r["asset_id"], r["recv_ms"], r["event_ts_ms"]
            m = tokens.get(token)
            if not m or not (m["start"] - 303) * 1000 <= rx < (m["start"] + 3) * 1000:
                continue
            p = r["payload"]
            if (
                p["asset_id"] != token
                or p["market"] != m["condition"]
                or r["slug"] != m["slug"]
            ):
                raise ValueError("Unmatched market or token")
            if kind == "best_bid_ask":
                observations[token].append(
                    (rx, ts, float(p["best_bid"]), float(p["best_ask"]))
                )
            elif p["side"] == "BUY" and p.get("transaction_hash"):
                key = (p["transaction_hash"], ts, p["price"], p["size"])
                prints[token].setdefault(
                    key, (ts, rx, float(p["price"]), float(p["size"]))
                )
    books = {}
    for token, seq in observations.items():
        seq.sort(key=lambda r: r[0])
        books[token] = ([r[0] for r in seq], seq)
    for r in rows(ARCHIVE, DAY, "markets"):
        if r["start_sec"] * 1000 in markets:
            assert r["raw"]["feeSchedule"]["takerOnly"]
    return markets, settlements, books, prints


def results(data, rule, stress):
    markets, settlements, books, prints = data
    cash = equity = peak = 100.0
    dd = 0.0
    positions = {}
    records = []
    counts = Counter()
    assert rule["require_both_buys"] is False
    price = rule["limit"] / 1000
    quantity = 9.99

    def postable(m, at):
        for token in (m["up"], m["down"]):
            times, frames = books.get(token, ([], []))
            idx = bisect_right(times, at) - 1
            if idx < 0:
                return False
            rx, src, bid, ask = frames[idx]
            if not (
                0 < bid < ask < 1
                and bid < price
                and min(rx, src) >= at - 3000
                and max(rx, src) <= at
            ):
                return False
        return True

    events = [(t, 0, slug, winner) for t, slug, winner in settlements]
    for begin, m in markets.items():
        if m["min_size"] > quantity:
            continue
        t = next(
            (x for x in range(begin - 300000, begin - 10000, 3000) if postable(m, x)),
            None,
        )
        if t is None:
            counts["no_entry"] += 1
        else:
            events.append((t, 1, m["slug"], m))

    for at, kind, slug, value in sorted(events):
        if kind == 0:
            if slug in positions:
                pos = positions.pop(slug)
                credit = quantity - pos[value] + pos["sold_revenue"]
                gain = credit - 10
                cash += credit
                equity += gain
                peak = max(peak, equity)
                dd = max(dd, peak - equity)
                records.append(dict(**pos, winner=value, settled_ms=at, pnl=gain))
            continue
        if cash < 10 - 1e-8:
            counts["cash"] += 1
            continue
        m = value
        cash -= 10
        active = at + (3000 if stress else 1000)
        cancel = (m["start"] + rule["cancel_offset"] + (2 if stress else 0)) * 1000
        sell = {"Up": 0.0, "Down": 0.0}
        if postable(m, active):
            for side in sell:
                trades = prints.get(m[side.lower()], {}).values()
                qty = sum(
                    int(q * 100 + 1e-8) / 100
                    for t, rx, p, q in trades
                    if active < t < cancel and p > price and q > 0
                )
                sell[side] = min(quantity, qty)
        else:
            counts["passive_reject"] += 1
        proceeds = sum(sell.values()) * (price - (0.01 if stress else 0))
        positions[slug] = dict(
            market=slug, decision_ms=at, active_ms=active, **sell, sold_revenue=proceeds
        )
    assert not positions
    assert abs(cash - 100 - sum(p["pnl"] for p in records)) < 1e-6
    return dict(
        stress=stress,
        markets=len(markets),
        settled=len(records),
        traded=sum(p["Up"] + p["Down"] > 0 for p in records),
        two_legs=sum(min(p["Up"], p["Down"]) > 0 for p in records),
        net=round(cash - 100, 6),
        max_settled_drawdown=round(dd, 6),
        counts=dict(counts),
        records=records,
    )


if __name__ == "__main__":
    rule = json.loads((HERE.parent / "split/frozen.json").read_text())["rule"]
    data = market_tape()
    output = [results(data, rule, s) for s in (False, True)]
    (HERE / "october.json").write_text(json.dumps(output, indent=2) + "\n")
    print([{k: v for k, v in r.items() if k != "records"} for r in output])
