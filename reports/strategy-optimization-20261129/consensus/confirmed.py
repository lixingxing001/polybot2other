"""Recheck the already frozen August consensus rule using recovered official releases."""

import json
from pathlib import Path
import study

HERE = Path(__file__).resolve().parent
S = 1_000_000


def recover(markets, releases):
    for m in markets:
        extra = releases.get(m[0])
        if extra:
            _, _, _, _, _, published, winner = m
            if winner is not None and winner != extra["winner"]:
                raise ValueError(f"Conflicting official result for {m[0]}")
            m = (*m[:-2], max(published or 0, extra["release_us"]), extra["winner"])
        yield m


def chain_labels():
    file = HERE.parent / "split/confirmed-settlements.json"
    data = json.loads(file.read_text())
    assert not data["failed"]
    return {
        r["slug"]: {"winner": r["winner"], "release_us": r["release_seconds"] * S}
        for r in data["records"]
    }


def main():
    releases = chain_labels()
    locked = json.loads((HERE / "train.json").read_text())["choice"]
    output = {}
    sessions = {}
    for d in range(14, 22):
        day = f"2026-08-{d}"
        spot, twap = study.basis.feed(day)
        bars = study.basis.lead.candles(day)
        markets = recover(study.basis.lead.pm.day_data(day), releases)
        sessions[d] = [(m, study.signal(m, spot, twap, bars)) for m in markets]
    windows = {
        "dev": (14, 15),
        "holdout": (16, 17, 18),
        "extension": (19, 20, 21),
        "continuous": range(16, 22),
    }
    for label, days in windows.items():
        data = [row for day in days for row in sessions[day]]
        sims = [study.basis.account(data, locked, s) for s in (False, True)]
        output[label] = sims
        print(label, [{k: v for k, v in a.items() if k != "records"} for a in sims])
    (HERE / "confirmed.json").write_text(json.dumps(output, indent=2) + "\n")


if __name__ == "__main__":
    main()
