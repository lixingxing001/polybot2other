"""Replay all non-development TAIL windows from frozen quotes and sell prints."""

import gzip
import json
from pathlib import Path

import patient

HERE = Path(__file__).resolve().parent


def load(path):
    with gzip.open(path, "rt") as stream:
        return json.load(stream)


def replay(winter):
    spring = patient.reference_signals(HERE / "tail-extended.json.gz")
    autumn = [
        r for r in patient.reference_signals(patient.BASE) if r["date"] >= "2026-10"
    ]
    file = HERE / (winter + "-input.json.gz")
    winter_rows = patient.reference_signals(file)
    inputs = load(file)
    if inputs.get("tape_exclusions"):
        raise ValueError("Cannot price every selected winter signal")
    tapes = load(HERE / "exit-tapes.json.gz")["entries"] | inputs["tapes"]
    rows = sorted(winter_rows + spring + autumn, key=lambda row: row["cut"])
    if len({r["date"] for r in rows}) != len(rows):
        raise ValueError("Expected non-overlapping daily markets")
    if any("2026-06" <= r["date"] < "2026-10" for r in rows):
        raise ValueError("A development date entered validation")
    if json.loads((HERE / "train.json").read_text())["choice"] != 8:
        raise ValueError("The historical 8-hour rule must already be frozen")
    result = {}
    for name, share in [("base", 1), ("stress", 0.25)]:
        account = patient.evaluate(rows, 8, share, tapes=tapes)
        best = max(account["records"], key=lambda trade: trade["net"])
        account["best_date"] = best["date"]
        account["without_best"] = round(account["net"] - best["net"], 5)
        account["ending_cash"] = round(100 + account["net"], 5)
        result[name] = account
    return result


def main():
    result = {name: replay(name) for name in ("winter", "winter-fine")}
    (HERE / "validation.json").write_text(json.dumps(result, indent=2) + "\n")
    for period, cases in result.items():
        for name, a in cases.items():
            print(
                period,
                name,
                {
                    k: a[k]
                    for k in (
                        "signals",
                        "fills",
                        "winning_fills",
                        "net",
                        "fees",
                        "realized_drawdown",
                        "lower",
                        "upper",
                        "worst_path_min_cash",
                        "without_best",
                    )
                },
            )


if __name__ == "__main__":
    main()
