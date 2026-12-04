"""Reconcile the frozen 18 forward-confirmed entries and the tail taker against Gamma."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from urllib.parse import urlencode

BASE = Path(__file__).resolve().parent
ORIGINAL = BASE.parents[1] / "strategy-backtest-20261128/events"
SNAPSHOT = BASE / "cohort-official.json"
FIELDS = (
    "conditionId",
    "slug",
    "closed",
    "umaResolutionStatus",
    "outcomes",
    "outcomePrices",
    "closedTime",
)


def get_market(key):
    field, value = key
    url = "https://gamma-api.polymarket.com/markets?" + urlencode({field: value})
    response = []
    for closed in ("true", "false"):
        response = json.loads(
            subprocess.check_output(
                [
                    "curl",
                    "-fsSL",
                    "--max-time",
                    "18",
                    "--retry",
                    "2",
                    url + "&closed=" + closed,
                ]
            )
        )
        if response:
            break
    assert len(response) == 1
    market = response[0]
    assert market["slug" if field == "slug" else "conditionId"] == value
    return value, {name: market.get(name) for name in FIELDS}


def summarize(orders, markets):
    cost = fee = settled = net = pending = pending_qty = 0
    rows = []
    for row in orders:
        market = markets[row["key"]]
        paid = row["paid"]
        cost += paid
        fee += row["fee"]
        pnl = None
        if market["closed"] is True and market["umaResolutionStatus"] == "resolved":
            prices = [float(p) for p in json.loads(market["outcomePrices"])]
            outcomes = json.loads(market["outcomes"])
            assert sorted(prices) in ([0, 1], [0.5, 0.5]) and len(set(outcomes)) == 2
            pnl = round(row["qty"] * dict(zip(outcomes, prices))[row["side"]]) - paid
            settled += 1
            net += pnl
        else:
            pending += paid
            pending_qty += row["qty"]
        rows.append({**row, "pnl_micro": pnl})
    return {
        "fills": len(rows),
        "closed": settled,
        "spent": cost / 1e6,
        "fees": fee / 1e6,
        "realized": net / 1e6,
        "pending_basis": pending / 1e6,
        "total_pnl_bounds": [
            (net - pending) / 1e6,
            (net + pending_qty - pending) / 1e6,
        ],
        "rows": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh-official", action="store_true")
    args = parser.parse_args()
    source = json.loads((ORIGINAL / "observed-paper.json").read_text())
    event = []
    for row in source["event_orders"]:
        if row["qty"] > 0:
            assert (
                row["source_ms"]
                < row["first_ms"]
                < row["arrival_source_ms"]
                <= row["completed_ms"]
            )
            event.append(
                dict(
                    key=row["condition"],
                    side=row["side"],
                    paid=row["gross"] + row["fee"],
                    fee=row["fee"],
                    qty=row["qty"],
                    limit_px=row["limit_px"],
                )
            )
    tail = [
        dict(key=r["slug"], side="No", paid=r["spent"], fee=r["fee"], qty=r["qty"])
        for r in source["tail_5m_taker"]
        if r["qty"] > 0
    ]
    if args.refresh_official:
        keys = [("condition_ids", r["key"]) for r in event] + [
            ("slug", r["key"]) for r in tail
        ]
        with ThreadPoolExecutor(max_workers=6) as pool:
            markets = dict(pool.map(get_market, keys))
        SNAPSHOT.write_text(
            json.dumps(
                {
                    "asof_utc": datetime.now(timezone.utc).isoformat(),
                    "markets": markets,
                },
                indent=2,
            )
            + "\n"
        )
    archive = json.loads(SNAPSHOT.read_text())
    cases = {
        "event_baseline": event,
        "event_80_to_90": [r for r in event if 800000 <= r["limit_px"] < 900000],
        "tail_taker": tail,
    }
    print(
        json.dumps(
            {
                "entry_cutoff": source["read_utc"],
                "outcomes_checked": archive["asof_utc"],
                **{
                    key: summarize(rows, archive["markets"])
                    for key, rows in cases.items()
                },
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
