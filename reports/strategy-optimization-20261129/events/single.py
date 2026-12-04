"""Independent late-window favourite. Split data acquisition, intent freeze and settlement."""

import argparse
from bisect import bisect_right
from collections import Counter
from pathlib import Path
import re

from holdout import labels, ledger, metadata
from pair_replay import Book, cost as buy_cost, confirm_leg, fresh, replay
from price_band import dump, load, stamp

BASE = Path(__file__).resolve().parent
STAGES = {
    "develop": [
        "2026-05-26",
        "2026-05-27",
        "2026-05-28",
        *[f"2026-06-{d:02d}" for d in range(2, 7)],
    ],
    "test": [f"2026-06-{d:02d}" for d in range(7, 12)],
    "repeat": [f"2026-06-{d:02d}" for d in range(12, 17)],
}
SYMBOLS = {"btc", "eth", "sol", "xrp", "doge", "bnb", "hype"}


def path(stage, kind):
    return BASE / f"single-{stage}-{kind}.json"


def inputs(stage, cache):
    import duckdb

    if stage == "develop":
        old = (
            load(BASE / "pair-results.json") + load(BASE / "june-intents.json")["base"]
        )
    else:
        old = [
            replay(cache / (d + ".parquet"), cache / (d + ".duckdb"), d)
            for d in STAGES[stage]
        ]
    keys = sorted({q["market"] for day in old for q in day["intents_and_outcomes"]})
    meta = metadata(keys)
    snapshots = []
    for day in old:
        date = day["date"]
        name = "day" + date[-2:] if date.startswith("2026-05") else date
        db = duckdb.connect(str(cache / (name + ".duckdb")), read_only=True)
        for q in day["intents_and_outcomes"]:
            m = meta.get(q["market"])
            if not m:
                continue
            pattern = re.fullmatch(r"([a-z0-9]+)-updown-(5|15)m-(\d+)", m["slug"])
            if not pattern or pattern[1] not in SYMBOLS:
                continue
            end = (int(pattern[3]) + 60 * int(pattern[2])) * 1000
            if abs(stamp(m["end"]) - end) > 1000:
                continue
            if not 15_000 <= end - q["signal"] <= 180_000:
                continue
            token = q["tokens"][0]
            levels = db.execute(
                """SELECT token,rx,src,bid,ask,enough FROM books WHERE market=? AND token=?
                AND rx BETWEEN ? AND ? ORDER BY rx,src""",
                [q["market"], token, q["signal"] - 1000, q["signal"] + 10_000],
            ).fetchall()
            proposals = [
                r
                for r in levels
                if r[1] <= q["signal"]
                and r[2] == q["signal_source_ms"][0]
                and r[4] == q["limits"][0]
            ]
            assert proposals, (q, levels)
            start = proposals[-1]
            future = [r for r in levels if r[1] > q["signal"]]
            ticks = db.execute(
                """SELECT date_diff('milliseconds', TIMESTAMPTZ '1970-01-01 00:00:00+00',timestamp_received),
                        cast(new_tick_size*10000 AS INTEGER) FROM read_parquet(?) WHERE event_type='tick_size_change'
                        AND asset_id=? AND new_tick_size IS NOT NULL ORDER BY timestamp_received""",
                [str(cache / (name + ".parquet")), token],
            ).fetchall()
            snapshots.append(
                dict(
                    date=date,
                    m=q["market"],
                    tokens=q["tokens"],
                    signal=q["signal"],
                    end=end,
                    original=start,
                    updates=future,
                    ticks=ticks,
                )
            )
        db.close()
    return {
        "meta": meta,
        "snapshots": snapshots,
        "input_intents": sum(len(x["intents_and_outcomes"]) for x in old),
        "coverage": [
            {
                "date": day["date"],
                "raw_url": day["file"],
                "sha256": day["sha256"],
                "book_count": day["coverage"]["full_snapshots"],
            }
            for day in old
        ],
    }


def build(stage, data, rule, stress):
    cases = {d: [] for d in STAGES[stage]}
    reasons = Counter()
    for q in data["snapshots"]:
        initial = Book(*q["original"])
        assert fresh(initial)
        if rule == "B" and initial.ask < 9000:
            reasons["initial_under_90"] += 1
            continue
        limit = initial.ask + 100
        at = q["signal"] + 10_000
        price = 0
        reason = "no_fresh_update"
        for raw in q["updates"]:
            b = Book(*raw)
            t = bisect_right(q["ticks"], [b.received, 10000])
            tick = q["ticks"][t - 1][1] if t else 100
            px = confirm_leg(
                b,
                initial.token,
                q["signal"],
                initial.source,
                limit,
                6000 if stress else 1000,
                tick if stress else 0,
            )
            if px is None:
                continue
            at = b.received
            if not px:
                reason = "confirmation_or_limit"
            elif q["end"] - at < 8000:
                reason = "expiry_too_close"
            elif b.ask < initial.ask - 300 or b.bid < initial.bid - 300:
                reason = "favourite_moved_down"
            elif b.ask - b.bid > 300:
                reason = "spread_widened"
            elif rule == "B" and (b.ask < 9000 or b.bid < initial.bid):
                reason = "bid_or_favourite_not_preserved"
            else:
                price = px
                reason = "filled"
            break
        reasons[reason] += 1
        cases[q["date"]].append(
            dict(
                market=q["m"],
                tokens=q["tokens"],
                signal=q["signal"],
                first_at=at,
                decision_at=at,
                reserve=buy_cost(limit),
                prices=[price, 0],
                reason=reason,
            )
        )
    return {
        "cases": [{"date": d, "intents_and_outcomes": r} for d, r in cases.items()],
        "reasons": dict(reasons),
    }


def passed(result):
    return (
        result["settled_net"] > 0
        and sum(r.get("filled", 0) for r in result["per_entry_day"].values()) >= 3
        and sum(r.get("filled", 0) > 0 for r in result["per_entry_day"].values()) >= 2
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("stage", choices=STAGES)
    p.add_argument("--cache", type=Path)
    p.add_argument("--freeze", action="store_true")
    p.add_argument("--capture-labels", action="store_true")
    args = p.parse_args()
    stage = args.stage
    if args.cache:
        dump(path(stage, "inputs"), inputs(stage, args.cache))
        return
    data = load(path(stage, "inputs"))
    if args.freeze:
        rules = (
            ["A", "B"]
            if stage == "develop"
            else [load(path("develop", "results"))["selected"]]
        )
        assert all(rules)
        dump(
            path(stage, "intents"),
            {
                r: {s: build(stage, data, r, s == "stress") for s in ["base", "stress"]}
                for r in rules
            },
        )
        return
    intents = load(path(stage, "intents"))
    if args.capture_labels:
        keys = sorted(
            {
                q["market"]
                for v in intents.values()
                for a in v.values()
                for c in a["cases"]
                for q in c["intents_and_outcomes"]
                if q["prices"][0]
            }
        )
        dump(path(stage, "labels"), labels(keys))
    official = load(path(stage, "labels"))
    scores = {}
    for k, v in intents.items():
        scores[k] = {
            s: ledger(t["cases"], data["meta"], official) for s, t in v.items()
        }
    success = [
        k for k, sc in scores.items() if all(passed(item) for item in sc.values())
    ]
    out = {
        "selected": max(success, key=lambda k: scores[k]["stress"]["settled_net"])
        if success
        else None,
        "scores": scores,
    }
    dump(path(stage, "results"), out)
    for k, v in scores.items():
        print(
            k,
            {
                s: (
                    round(a["settled_net"], 5),
                    sum(r.get("filled", 0) for r in a["per_entry_day"].values()),
                )
                for s, a in v.items()
            },
        )
    print("eligible", out["selected"])


if __name__ == "__main__":
    main()
