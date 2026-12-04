"""Test whether persistent rich executable BTC bids carry information beyond a spot-only model."""

from bisect import bisect_right
from importlib.util import spec_from_file_location, module_from_spec
from pathlib import Path
import argparse, json

HERE = Path(__file__).resolve().parent
spec = spec_from_file_location("basis_study", HERE.parent / "basis/study.py")
basis = module_from_spec(spec)
spec.loader.exec_module(basis)
S = basis.S


def signal(m, spot, twap, bars):
    _, start_us, book, _, meta, *_ = m
    start = start_us // S
    end = start + 300
    if not book or start not in twap or "fee_schedule" not in meta:
        return {}
    f = meta["fee_schedule"]
    if f.get("exponent") != 1:
        return {}
    times = [r[0] for r in book]
    out = {}
    for sec in range(end - 180, end - 14, 2):
        at = sec * S
        i = bisect_right(times, at) - 1
        j = bisect_right(times, at - 5 * S) - 1
        if i < 0 or j < 0 or twap[start][0] > at:
            continue
        rx, src, bid, ask, size = book[i]
        old, old_src, pbid, pask, _ = book[j]
        if not (
            at - S <= min(rx, src) <= max(rx, src) <= at
            and at - 6 * S <= min(old, old_src) <= max(old, old_src) <= at - 5 * S
            and 0.7 <= pbid < pask < 1
            and 0.70 <= ask <= 0.95
            and 0 < bid < ask
            and ask - bid <= 0.03000001
        ):
            continue
        cap = round(ask + 0.01, 6)
        qty = max(5, meta["minimum"])
        if qty > size or qty * cap * (1 + f["rate"] * (1 - cap)) > 10:
            continue
        p = basis.estimate(sec, twap[start][1], end, spot, bars)
        if p is None:
            continue
        for threshold in (0.1, 0.2):
            if threshold not in out and bid - p >= threshold:
                out[threshold] = (at, cap, qty, f["rate"], p)
        if len(out) == 2:
            break
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("train", "test", "october"))
    stage = parser.parse_args().stage
    if stage == "train":
        days = ["2026-08-14", "2026-08-15"]
        thresholds = (0.1, 0.2)
    else:
        choice = json.loads((HERE / "train.json").read_text())["choice"]
        if choice is None:
            raise SystemExit("No eligible development rule")
        thresholds = [choice]
        days = (
            ["2026-10-18"]
            if stage == "october"
            else [f"2026-08-{d}" for d in (16, 17, 18)]
        )
    data = []
    for day in days:
        spot, twap = basis.feed(day)
        bars = basis.lead.candles(day)
        markets = (
            basis.lead.october() if stage == "october" else basis.lead.pm.day_data(day)
        )
        data.extend((m, signal(m, spot, twap, bars)) for m in markets)
    output = {
        str(t): [basis.account(data, t, s) for s in (False, True)] for t in thresholds
    }
    eligible = [
        t
        for t in thresholds
        if all(s["settled"] >= 10 and s["worst"] > 0 for s in output[str(t)])
    ]
    best = (
        max(eligible, key=lambda t: min(s["worst"] for s in output[str(t)]))
        if eligible
        else None
    )
    (HERE / (stage + ".json")).write_text(
        json.dumps(dict(choice=best, trials=output), indent=2) + "\n"
    )
    for t, sims in output.items():
        print(t, [{k: v for k, v in s.items() if k != "records"} for s in sims])


if __name__ == "__main__":
    main()
