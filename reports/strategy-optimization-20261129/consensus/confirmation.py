"""Separate the buyer's quote recheck from the eventual execution event."""

import argparse
from bisect import bisect_left, bisect_right
import json
from pathlib import Path
from confirmed import chain_labels, recover
from study import basis, signal, S

HERE = Path(__file__).resolve().parent


def confirmed_order(order, books, close_us):
    signal_at, limit, quantity, rate, prediction = order
    times = [b[0] for b in books]
    initial = books[bisect_right(times, signal_at) - 1]
    due = signal_at + S
    for b in books[bisect_left(times, due) :]:
        receipt, source, bid, ask, size = b
        if receipt > min(due + 2 * S, close_us - 1):
            return None
        if not due < source <= receipt or receipt - source > S:
            continue
        if not (
            0.7 <= bid < ask <= limit
            and ask - bid <= 0.03000001
            and min(bid - initial[2], ask - initial[3]) >= -0.005
            and size >= quantity
        ):
            return None
        return receipt, limit, quantity, rate, prediction
    return None


def run(days):
    released = chain_labels()
    data = []
    counts = {"signals": 0, "confirmed": 0, "markets": 0}
    for day in days:
        spot, twap = basis.feed(day)
        bars = basis.lead.candles(day)
        if day.startswith("2026-10"):
            markets = basis.lead.october()
        else:
            markets = recover(basis.lead.pm.day_data(day), released)
        for m in markets:
            counts["markets"] += 1
            o = signal(m, spot, twap, bars).get(0.20)
            result = {}
            if o:
                counts["signals"] += 1
                confirmed = confirmed_order(o, m[2], m[1] + 300 * S)
                if confirmed:
                    result[0.20] = confirmed
                    counts["confirmed"] += 1
            data.append((m, result))
    sims = [basis.account(data, 0.20, stress) for stress in (False, True)]
    return dict(counts=counts, scenarios=sims)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("stage", choices=("dev", "test", "october"))
    stage = p.parse_args().stage
    days = ["2026-08-14", "2026-08-15"]
    if stage != "dev":
        train = json.loads((HERE / "confirmation-dev.json").read_text())
        if not all(
            s["worst"] > 0 and s["settled"] >= 10 and not s["open"]
            for s in train["scenarios"]
        ):
            raise SystemExit("Reconfirmation rule did not qualify")
        days = (
            [f"2026-08-{d}" for d in range(19, 22)]
            if stage == "test"
            else ["2026-10-18"]
        )
    result = run(days)
    (HERE / f"confirmation-{stage}.json").write_text(
        json.dumps(result, indent=2) + "\n"
    )
    print(
        result["counts"],
        [{k: v for k, v in r.items() if k != "records"} for r in result["scenarios"]],
    )


if __name__ == "__main__":
    main()
