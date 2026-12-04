"""Locked five-hour June test, with one continuous cash ledger and post-intent labels."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import heapq
import json
from pathlib import Path

from pair_replay import AMOUNT, BASE_URL, MICRO, cost, replay
from price_band import dump, load, stamp
from threshold import get

BASE = Path(__file__).resolve().parent
DATES = ["2026-06-%02d" % i for i in range(2, 7)]
EXEC = BASE / "june-intents.json"
METADATA = BASE / "june-market-input.json"
LABELS = BASE / "june-labels.json"


def metadata(keys):
    # Read static contract identifiers and min size separately from outcomes.
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import urlencode

    def fetch(key):
        url = "https://gamma-api.polymarket.com/markets?" + urlencode(
            {"condition_ids": key}
        )
        data = get(url + "&closed=true") or get(url + "&closed=false")
        if len(data) != 1 or data[0]["conditionId"] != key:
            return key, None
        m = data[0]
        events = m.get("events") or []
        return key, {
            "slug": m["slug"],
            "created": m.get("createdAt"),
            "end": m.get("endDate"),
            "min": m.get("orderMinSize"),
            "tokens": json.loads(m["clobTokenIds"]),
            "event": events[0]["slug"] if len(events) == 1 else None,
        }

    with ThreadPoolExecutor(max_workers=8) as pool:
        return dict(pool.map(fetch, keys))


def labels(keys):
    from concurrent.futures import ThreadPoolExecutor
    from settle_pairs import capture

    with ThreadPoolExecutor(max_workers=8) as pool:
        return dict(pool.map(capture, keys))


def actions(raw, meta):
    decisions = []
    seen = set()
    excluded = Counter()
    for report in raw:
        for entry in sorted(
            report["intents_and_outcomes"], key=lambda r: (r["signal"], r["market"])
        ):
            condition = entry["market"]
            m = meta.get(condition)
            if condition in seen:
                excluded["repeat_condition"] += 1
                continue
            seen.add(condition)
            if (
                not m
                or m["min"] is None
                or not m["created"]
                or not m["end"]
                or not m["event"]
            ):
                excluded["missing_contract_data"] += 1
                continue
            assert set(m["tokens"]) == set(entry["tokens"]) and len(m["tokens"]) == 2
            if float(m["min"]) > AMOUNT:
                excluded["minimum"] += 1
                continue
            if not stamp(m["created"]) <= entry["signal"] < stamp(m["end"]):
                excluded["outside_scheduled_life"] += 1
                continue
            a, b = entry["prices"]
            if entry["first_at"] >= stamp(m["end"]):
                a = b = 0
            if entry["decision_at"] >= stamp(m["end"]):
                b = 0
            decisions.append(
                dict(
                    **{
                        k: v
                        for k, v in entry.items()
                        if k not in ("prices", "spent", "result", "fees_micro")
                    },
                    date=report["date"],
                    parent=m["event"],
                    slug=m["slug"],
                    prices=[a, b],
                )
            )
    return decisions, excluded


def ledger(raw, meta, official):
    rows, excluded = actions(raw, meta)
    cash = 100 * MICRO
    open_cost = reserved = 0
    peak_settled = cash
    max_settled_drawdown = 0
    min_cash = cash
    max_open = max_total = max_event = 0
    open_by_parent = Counter()
    heap = []
    serial = 0
    performance = defaultdict(Counter)
    daily_wallet = {}
    accepted = []

    def later(at, kind, amount, parent):
        nonlocal serial
        serial += 1
        heapq.heappush(heap, (at, serial, kind, amount, parent))

    def process(t):
        nonlocal \
            cash, \
            reserved, \
            open_cost, \
            max_open, \
            max_total, \
            max_event, \
            peak_settled, \
            max_settled_drawdown
        while heap and heap[0][0] <= t:
            _, _, kind, amount, parent = heapq.heappop(heap)
            if kind == "fill":
                reserved -= amount
                open_cost += amount
                open_by_parent[parent] += amount
            elif kind == "release":
                reserved -= amount
                cash += amount
            elif kind == "payout":
                paid, payout = amount
                open_cost -= paid
                open_by_parent[parent] -= paid
                cash += payout
            settled_equity = cash + open_cost + reserved
            peak_settled = max(peak_settled, settled_equity)
            max_settled_drawdown = max(
                max_settled_drawdown, peak_settled - settled_equity
            )
            assert min(cash, reserved, open_cost) >= 0
            max_open = max(max_open, open_cost)
            max_event = max(max_event, open_by_parent[parent])
            max_total = max(max_total, open_cost + reserved)

    by_day = defaultdict(list)
    for q in rows:
        by_day[q["date"]].append(q)
    for day in raw:
        date = day["date"]
        stats = performance[date]
        for q in by_day[date]:
            t = q["signal"]
            process(t)
            parent = q["parent"]
            if cash < q["reserve"]:
                excluded["insufficient_cash"] += 1
                continue
            cash -= q["reserve"]
            reserved += q["reserve"]
            min_cash = min(min_cash, cash)
            max_total = max(max_total, reserved + open_cost)
            a, b = q["prices"]
            condition = q["market"]
            label = official.get(condition)
            # Never reconstruct executable prices after an official closure.
            close = (
                stamp(label["closedTime"])
                if label and label.get("closedTime")
                else None
            )
            if close and close <= q["first_at"]:
                a = b = 0
            if close and close <= q["decision_at"]:
                b = 0
            spent = cost(a) + cost(b)
            if a:
                later(q["first_at"], "fill", cost(a), parent)
            if b:
                later(q["decision_at"], "fill", cost(b), parent)
            later(q["decision_at"], "release", q["reserve"] - spent, parent)
            stats["intents"] += 1
            stats["filled"] += int(bool(a))
            stats["paired"] += int(bool(b))
            stats["spent_micro"] += spent
            stats["fee_micro"] += spent - AMOUNT * 100 * (a + b)
            payout = None
            if (
                a
                and label
                and label["closed"]
                and label["umaResolutionStatus"] == "resolved"
            ):
                tokens = json.loads(label["clobTokenIds"])
                prices = list(map(float, json.loads(label["outcomePrices"])))
                assert sorted(prices) in ([0, 1], [0.5, 0.5]) and set(tokens) == set(
                    q["tokens"]
                )
                rate = dict(zip(tokens, prices))
                payout = round(
                    AMOUNT
                    * MICRO
                    * (rate[q["tokens"][0]] + (rate[q["tokens"][1]] if b else 0))
                )
                stats["settled_net_micro"] += payout - spent
                stats["wins"] += int(payout > spent)
                if close:
                    later(
                        max(close + 1_000, q["decision_at"] + 1),
                        "payout",
                        (spent, payout),
                        parent,
                    )
                else:
                    stats["payout_time_unknown_micro"] += payout
            elif a:
                stats["unsettled_micro"] += spent
            accepted.append(
                {
                    "market": condition,
                    "parent": parent,
                    "date": date,
                    "time": t,
                    "prices": [a, b],
                    "qty_per_leg": AMOUNT,
                    "spent_micro": spent,
                    "payout_micro": payout,
                    "closed_time_ms": close,
                }
            )
        finish = (
            int(
                datetime.fromisoformat(date).replace(tzinfo=timezone.utc).timestamp()
                * 1000
            )
            + 3_600_000
        )
        process(finish)
        daily_wallet[date] = {
            "available": cash / MICRO,
            "position_cost": open_cost / MICRO,
            "reserved": reserved / MICRO,
        }
    process(float("inf"))
    return {
        "per_entry_day": dict(performance),
        "daily_at_0100_utc": daily_wallet,
        "excluded": dict(excluded),
        "max_open_usd": max_open / MICRO,
        "max_settlement_drawdown_usd": max_settled_drawdown / MICRO,
        "max_open_plus_reserved_usd": max_total / MICRO,
        "max_single_parent_open_usd": max_event / MICRO,
        "min_cash_usd": min_cash / MICRO,
        "cash_after_known_payouts": cash / MICRO,
        "still_locked": (open_cost + reserved) / MICRO,
        "settled_net": sum(x["settled_net_micro"] for x in performance.values())
        / MICRO,
        "ledger": accepted,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--download",
        action="store_true",
        help="Fetch missing raw archives into --cache before replay.",
    )
    p.add_argument("--cache", type=Path)
    p.add_argument("--metadata", action="store_true")
    p.add_argument("--labels", action="store_true")
    a = p.parse_args()
    if a.cache:
        a.cache.mkdir(parents=True, exist_ok=True)
        if a.download:
            import subprocess

            for date in DATES:
                destination = a.cache / (date + ".parquet")
                if not destination.exists():
                    temporary = destination.with_suffix(".download")
                    subprocess.run(
                        [
                            "curl",
                            "-fsSL",
                            "--retry",
                            "3",
                            "--max-time",
                            "600",
                            "-o",
                            str(temporary),
                            BASE_URL.format(date),
                        ],
                        check=True,
                    )
                    temporary.rename(destination)
        cases = {}
        for scenario, latency, stress in (
            ("base", 1000, False),
            ("stress", 6000, True),
        ):
            cases[scenario] = [
                replay(
                    a.cache / (d + ".parquet"),
                    a.cache / (d + ".duckdb"),
                    d,
                    latency,
                    stress,
                )
                for d in DATES
            ]
        dump(EXEC, cases)
        return
    cases = load(EXEC)
    keys = sorted(
        {r["market"] for day in cases["base"] for r in day["intents_and_outcomes"]}
    )
    if a.metadata:
        dump(METADATA, metadata(keys))
        return
    meta = load(METADATA)
    if a.labels:
        settled_keys = sorted(
            {
                q["market"]
                for raw in cases.values()
                for q in actions(raw, meta)[0]
                if q["prices"][0]
            }
        )
        dump(LABELS, labels(settled_keys))
    official = load(LABELS)
    print(
        json.dumps({k: ledger(v, meta, official) for k, v in cases.items()}, indent=2)
    )


if __name__ == "__main__":
    main()
