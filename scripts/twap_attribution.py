"""Match actual sales and the official dollar payout on precisely the same shares."""
from collections import Counter, defaultdict
from pathlib import Path
import argparse
import gzip
import json
import sqlite3

MICRO = 1_000_000


def summarize(db, winners):
    db.row_factory = sqlite3.Row
    by_market = defaultdict(list)
    for trade in db.execute("SELECT * FROM trades ORDER BY at_ms, id"):
        by_market[trade["slug"]].append(trade)
    counts = Counter()
    amounts = Counter()
    groups = defaultdict(Counter)
    for slug, trades in by_market.items():
        buy, *rest = trades
        assert buy["action"] == "BUY" and all(t["action"] != "BUY" for t in rest)
        winner = winners.get(slug)
        if winner not in ("Up", "Down", "Void"):
            counts["without_official_result"] += 1
            continue
        win = winner == buy["side"]
        def payout(shares):
            return shares // 2 if winner == "Void" else shares * win
        paid = buy["gross"] + buy["fee"]
        actual = sum(t["pnl"] for t in rest)
        hold = payout(buy["qty"]) - paid
        sells = [t for t in rest if t["action"] == "SELL"]
        proceeds = sum(t["gross"] - t["fee"] for t in sells)
        differential = proceeds - sum(payout(t["qty"]) for t in sells)
        assert abs(actual - hold - differential) <= 1  # odd microshare on a void
        counts["markets"] += 1
        counts["sales"] += len(sells)
        counts["bought_winning_side"] += win
        amounts["actual"] += actual
        amounts["hold"] += hold
        amounts["entry_fees"] += buy["fee"]
        amounts["sale_fees"] += sum(t["fee"] for t in sells)
        if sells:
            label = "helped" if differential > 0 else "hurt" if differential < 0 else "unchanged"
            counts[label] += 1
            amounts[label] += differential
        else:
            counts["no_sale"] += 1
        p = buy["p_up"] if buy["side"] == "Up" else 1 - buy["p_up"]
        elapsed = buy["at_ms"] / 1000 - int(slug.rsplit("-", 1)[1])
        phase = "first_60s" if elapsed <= 60 else "last_60s" if elapsed >= 240 else "middle_180s"
        price = paid / buy["qty"]
        band = "below_20c" if price < .20 else "20_to_50c" if price < .50 else "50c_or_more"
        for bucket in (phase, band, buy["side"], "all"):
            g = groups[bucket]
            g.update(markets=1, won=win, sum_model=p, sum_price=price, actual=actual, hold=hold)
    breakdown = {key: dict(markets=g["markets"], won=g["won"], model=g["sum_model"]/g["markets"],
                    price=g["sum_price"]/g["markets"], win=g["won"]/g["markets"],
                    net=g["actual"]/MICRO, hold=g["hold"]/MICRO) for key,g in groups.items()}
    return dict(counts=dict(counts), dollars={k:v/MICRO for k,v in amounts.items()}, breakdown=breakdown)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("ledger", type=Path)
    p.add_argument("archive", type=Path)
    opt = p.parse_args()
    with gzip.open(opt.archive, "rt") as f:
        winners = {r[1]:r[-2] for r in map(json.loads, f) if r[0] == "m"}
    with sqlite3.connect(f"file:{opt.ledger.resolve()}?mode=ro", uri=True) as db:
        print(json.dumps(summarize(db, winners), indent=2))
