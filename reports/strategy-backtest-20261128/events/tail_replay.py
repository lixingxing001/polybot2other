"""Signal-only hold-to-settlement scenarios using dated price bands and archived official outcomes."""
from collections import Counter, defaultdict
from datetime import UTC, datetime
from decimal import Decimal
import gzip
import json
from pathlib import Path
import sys

DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DIR.parents[2] / "src"))
from polybot2other.tail_market import close_history, select_candidate


def summary(rows):
    pnls = [5 * (r["pay"] / r["p"] - 1) for r in rows]
    stress = [5 * (r["pay"] / (r["p"] + .01) - 1) for r in rows]
    consecutive = worst = peak = balance = drawdown = 0
    for row in sorted(rows, key=lambda r: (r["closed"], r["date"])):
        consecutive = 0 if row["pay"] else consecutive + 1
        worst = max(worst, consecutive)
        balance += 5 * (row["pay"] / row["p"] - 1)
        peak = max(peak, balance)
        drawdown = max(drawdown, peak - balance)
    return {"signals": len(rows), "wins": sum(r["pay"] for r in rows),
            "hypothetical_gross_usd": round(sum(pnls), 2),
            "plus_1_cent_usd": round(sum(stress), 2),
            "max_settled_drawdown_usd": round(drawdown, 2), "max_consecutive_losses": worst,
            "gross_excluding_best_single_signal_usd": round(sum(pnls) - max(pnls), 2) if pnls else None}


def run():
    with gzip.open(DIR / "tail-input.json.gz", "rt") as file:
        data = json.load(file)
    # Keep original open/close timestamps. The strategy consumes columns 0, 4 and 6.
    candles = {hour: [[t, None, None, None, px, None, end] for t, px, end in bars]
               for hour, bars in data["bars"].items()}
    groups = defaultdict(list)
    for r in data["quotes"]:
        assert r["opened"] <= r["cut"] and (r["closed"] is None or r["cut"] < r["closed"])
        groups[r["family"], r["date"]].append(r)
    signals = []
    skipped = Counter()
    for (family, day), strikes in sorted(groups.items()):
        usable = [r for r in strikes if r["report"] == "usable"]
        cut = strikes[0]["cut"]
        assert all(r["cut"] == cut and 0 <= cut-r["qts"] <= 14400 and r["qts"] + r["width"] <= cut
                   for r in usable)
        if family == "daily" and any(r["report"] == "request_error" for r in strikes):
            skipped["missing_response"] += 1
            continue
        if not usable:
            skipped["no_usable_quote"] += 1
            continue
        if family == "daily":
            spot, history = close_history(candles[str(datetime.fromtimestamp(cut, UTC).hour)], cut)
            prices = {r["token"]: {"price": r["p"], "start": r["qts"], "width": r["width"]} for r in usable}
            _, chosen, reason = select_candidate(strikes, prices, history, spot)
        else:
            # Monthly price-only comparator is distinct from the multi-rung monthly strategy.
            options = [r for r in usable if .03 <= r["p"] <= .07]
            chosen = min(options, key=lambda r: (abs(Decimal(str(r["p"])) - Decimal(".05")), r["strike"]),
                         default=None)
            reason = ""
        if chosen is None:
            skipped[family + "_outside_range"] += 1
            continue
        assert chosen["pay"] in (0, 1) and chosen["closed"] is not None
        signals.append(dict(chosen, passed=not reason))
    matched = [r for r in signals if r["family"] == "daily" and r["passed"]]
    periods = {"jun_oct_previously_studied": [r for r in matched if r["date"] < "2026-11"],
               "nov_1_27_extension": [r for r in matched if r["date"] >= "2026-11"],
               "nov_25_27_since_initial_study": [r for r in matched if r["date"] >= "2026-11-25"]}
    return {"quote_rows": len(data["quotes"]), "eligible_dates": dict(Counter(f for f, d in groups)),
            "skips": dict(skipped), "daily_signal_scenarios": {k: summary(v) for k, v in periods.items()},
            "monthly_jan_oct_price_only_control": summary([r for r in signals if r["family"] == "monthly"]),
            "daily_november_signals": [{k: r[k] for k in ("date", "slug", "p", "pay", "probability", "cut", "qts", "width")}
                                       for r in periods["nov_1_27_extension"]]}


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, indent=2))
