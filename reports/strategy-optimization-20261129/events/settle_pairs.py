"""Read all official labels after paired-quote intentions are frozen."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from cohort import FIELDS
from threshold import get

BASE = Path(__file__).resolve().parent
LABELS = BASE / "pair-official.json"


def capture(cond):
    url = "https://gamma-api.polymarket.com/markets?condition_ids=" + cond
    payload = get(url + "&closed=true") or get(url + "&closed=false")
    if not payload:
        return cond, None
    assert len(payload) == 1 and payload[0]["conditionId"] == cond
    return cond, {
        k: payload[0].get(k) for k in [*FIELDS, "orderMinSize", "clobTokenIds"]
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture-labels", action="store_true")
    args = parser.parse_args()
    cases = json.loads((BASE / "pair-results.json").read_text())
    all_fills = {
        o["market"]
        for day in cases
        for o in day["intents_and_outcomes"]
        if o["result"] in {"paired", "high_leg_only"}
    }
    if args.capture_labels:
        with ThreadPoolExecutor(max_workers=6) as pool:
            labels = dict(pool.map(capture, sorted(all_fills)))
        LABELS.write_text(json.dumps(labels, indent=2) + "\n")
    labels = json.loads(LABELS.read_text())
    assert set(labels) == all_fills
    output = []
    for day in cases:
        confirmed = gross = fees = settled_profit = open_cost = open_qty = 0
        invalid_min_size = []
        for order in day["intents_and_outcomes"]:
            if order["result"] not in {"paired", "high_leg_only"}:
                continue
            m = labels[order["market"]]
            if not m or m.get("orderMinSize") is None or float(m["orderMinSize"]) > 5:
                invalid_min_size.append(order["market"])
                continue
            tokens = json.loads(m["clobTokenIds"])
            assert set(order["tokens"]) == set(tokens) and len(tokens) == 2
            confirmed += 1
            gross += order["spent"]
            fees += order["fees_micro"]
            if order["result"] == "paired":
                settled_profit += 5_000_000 - order["spent"]
                continue
            if not (m["closed"] and m["umaResolutionStatus"] == "resolved"):
                open_cost += order["spent"]
                open_qty += 5_000_000
                continue
            payouts = list(map(float, json.loads(m["outcomePrices"])))
            assert sorted(payouts) in ([0, 1], [0.5, 0.5])
            settled_profit += (
                round(5_000_000 * dict(zip(tokens, payouts))[order["tokens"][0]])
                - order["spent"]
            )
        output.append(
            dict(
                date=day["date"],
                confirmed_fills=confirmed,
                gross_plus_fee=gross / 1e6,
                fees=fees / 1e6,
                final_official_or_pair_pnl=settled_profit / 1e6,
                unresolved_cost=open_cost / 1e6,
                total_pnl_bounds=[
                    (settled_profit - open_cost) / 1e6,
                    (settled_profit - open_cost + open_qty) / 1e6,
                ],
                unknown_or_invalid_min_size=invalid_min_size,
            )
        )
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
