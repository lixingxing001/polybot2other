"""Verify a patient daily BTC limit buy with same-token, same-market sell prints."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
import gzip
import json
from pathlib import Path
import sys
from urllib.parse import urlencode
from urllib.request import urlopen, Request
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "src"))
from polybot2other.tail_market import close_history, select_candidate
from polybot2other.tail_patient import plan_patient_order, trade_through, validate_tape

BASE = ROOT / "reports/strategy-backtest-20261128/events/tail-input.json.gz"
CACHE = ROOT / "data/backtest-cache/optimization-20261129/tail"
D = Decimal


def reference_signals(path):
    with gzip.open(path, "rt") as f:
        data = json.load(f)
    candles = {
        h: [[t, None, None, None, px, None, end] for t, px, end in bars]
        for h, bars in data["bars"].items()
    }
    groups = defaultdict(list)
    for r in data["quotes"]:
        if r["family"] == "daily":
            groups[r["date"]].append(r)
    out = []
    for day, group in sorted(groups.items()):
        if any(r["report"] == "request_error" for r in group):
            continue
        cut = group[0]["cut"]
        bars = candles[str(datetime.fromtimestamp(cut, timezone.utc).hour)]
        usable = [r for r in group if r["report"] == "usable"]
        if not usable:
            continue
        if not all(
            r["cut"] == cut
            and r["opened"] <= cut
            and r["qts"] + r["width"] <= cut
            and cut - r["qts"] <= 14400
            for r in usable
        ):
            raise ValueError("Invalid reference input")
        spot, changes = close_history(bars, cut)
        prices = {
            r["token"]: {"price": r["p"], "start": r["qts"], "width": r["width"]}
            for r in usable
        }
        _, chosen, reason = select_candidate(group, prices, changes, spot)
        if chosen and not reason:
            out.append(
                {
                    k: chosen[k]
                    for k in (
                        "date",
                        "slug",
                        "token",
                        "condition",
                        "cut",
                        "p",
                        "closed",
                        "pay",
                    )
                }
            )
    return out


def get(url):
    for wait in (0, 1, 3):
        if wait:
            time.sleep(wait)
        try:
            with urlopen(
                Request(url, headers={"User-Agent": "EdgePulse-research/1"}), timeout=18
            ) as r:
                return json.load(r)
        except OSError:
            if wait == 3:
                raise


def fetch_signal(r):
    path = CACHE / (r["slug"] + ".json")
    if path.exists():
        validate_tape(json.loads(path.read_text()), r["condition"], r["token"])
        return
    raw = get("https://gamma-api.polymarket.com/markets/slug/" + r["slug"])
    if raw["conditionId"].lower() != r["condition"].lower() or raw["slug"] != r["slug"]:
        raise ValueError("Wrong market metadata for " + r["slug"])
    tokens = json.loads(raw["clobTokenIds"])
    index = tokens.index(r["token"])
    if (
        json.loads(raw["outcomes"])[index] != "No"
        or raw["closed"] is not True
        or raw["umaResolutionStatus"] != "resolved"
        or int(json.loads(raw["outcomePrices"])[index]) != r["pay"]
    ):
        raise ValueError("Unverified token or result for " + r["slug"])
    params = dict(
        condition=r["condition"],
        limit=500,
        side="SELL",
        taker_only="true",
        start=r["cut"] + 60,
        end=r["cut"] + 8 * 3600,
    )
    trades = {}
    floor_ts = float("inf")
    page_count = 0
    complete = False
    cursors = set()
    for _ in range(40):
        page = get("https://data-api.polymarket.com/v2/trades?" + urlencode(params))
        page_count += 1
        for t in page["data"]:
            ts = int(t["timestamp"])
            if (
                ts > floor_ts
                or t["condition_id"].lower() != r["condition"].lower()
                or t["side"] != "SELL"
            ):
                raise ValueError(
                    "Unexpected trade ordering, condition or taker side for "
                    + r["slug"]
                )
            floor_ts = ts
            if t["token_id"] == r["token"] and params["start"] <= ts <= params["end"]:
                identity = (
                    t["transaction_hash"],
                    str(t["price"]),
                    str(t["size"]),
                    ts,
                    t["token_id"],
                )
                trades[identity] = [ts, str(t["price"]), str(t["size"])]
        more = page["pagination"].get("has_more")
        if type(more) is not bool:
            raise ValueError("Missing tape pagination status")
        if floor_ts < params["start"] or not more:
            complete = True
            break
        cursor = page["pagination"]["next_cursor"]
        if not cursor or cursor in cursors:
            raise ValueError("Repeated trade cursor")
        cursors.add(cursor)
        params["cursor"] = cursor
    if not complete:
        raise ValueError("Incomplete tape after 40 pages: " + r["slug"])
    result = dict(
        minimum=raw.get("orderMinSize"),
        tick=raw.get("orderPriceMinTickSize"),
        fee=raw.get("feeSchedule"),
        fees_enabled=raw.get("feesEnabled"),
        closed=r["closed"],
        condition=r["condition"],
        token=r["token"],
        complete=complete,
        pages=page_count,
        trades=sorted(trades.values()),
    )
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(result))
    tmp.replace(path)


def evaluate(rows, hours, participation, *, tapes=None):
    orders = []
    rejected = []
    events = []
    for r in rows:
        if tapes is None:
            with (CACHE / (r["slug"] + ".json")).open() as f:
                data = json.load(f)
        else:
            data = tapes[r["slug"]]
        validate_tape(data, r["condition"], r["token"])
        order = plan_patient_order(r["p"], data)
        if order is None:
            rejected.append(r["slug"])
            continue
        price, fee, qty = order.price, order.fee_per_share, order.quantity
        known, prints = trade_through(
            order,
            data,
            condition=r["condition"],
            token=r["token"],
            entered=r["cut"] + 60,
            expires=r["cut"] + hours * 3600,
            participation=participation,
        )
        per_win = D(r["pay"]) - price - fee
        low_qty = qty if r["pay"] == 0 else known
        high_qty = qty if r["pay"] == 1 else known
        guaranteed = known * per_win
        lower = low_qty * per_win
        upper = high_qty * per_win
        row = dict(
            date=r["date"],
            slug=r["slug"],
            limit=float(price),
            requested=qty,
            matched=known,
            entered=r["cut"] + 60,
            closed=r["closed"],
            payout=r["pay"],
            prints=prints,
            fee=float(known * fee),
            cost=float(known * (price + fee)),
            net=float(guaranteed),
            lower=float(lower),
            upper=float(upper),
        )
        orders.append(row)
        events.extend(
            [
                (row["entered"], 1, -float(qty * (price + fee))),
                (row["closed"], 0, float(qty * (price + fee) + lower)),
            ]
        )
    cash = 100.0
    mincash = 100.0
    for _, _, delta in sorted(events):
        cash += delta
        mincash = min(cash, mincash)
    if mincash < 0:
        raise ValueError(
            "Independent allocation bounds do not hold; need separate cash paths"
        )
    equity = peak = 100.0
    dd = 0
    for o in sorted(orders, key=lambda o: o["closed"]):
        equity += o["net"]
        peak = max(peak, equity)
        dd = max(dd, peak - equity)
    return dict(
        signals=len(rows),
        metadata_rejected=rejected,
        orders=len(orders),
        fills=sum(r["matched"] > 0 for r in orders),
        winning_fills=sum(r["matched"] > 0 and r["payout"] == 1 for r in orders),
        net=round(equity - 100, 5),
        fees=round(sum(r["fee"] for r in orders), 5),
        lower=round(sum(r["lower"] for r in orders), 5),
        upper=round(sum(r["upper"] for r in orders), 5),
        worst_path_min_cash=round(mincash, 5),
        realized_drawdown=round(dd, 5),
        records=orders,
    )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("stage", choices=["train", "test", "spring", "all"])
    p.add_argument("--input", type=Path, default=BASE)
    p.add_argument("--spring-input", type=Path, default=HERE / "tail-extended.json.gz")
    p.add_argument("--fetch", action="store_true")
    args = p.parse_args()
    signals = reference_signals(args.input)
    if args.stage == "all":
        rows = sorted(
            signals + reference_signals(args.spring_input),
            key=lambda r: (r["cut"], r["slug"]),
        )
        if len({r["date"] for r in rows}) != len(rows):
            raise ValueError("Overlapping signal dates in continuous account replay")
    else:
        rows = [
            r
            for r in signals
            if (
                r["date"] < "2026-06"
                if args.stage == "spring"
                else "2026-06" <= r["date"] < "2026-10"
                if args.stage == "train"
                else r["date"] >= "2026-10"
            )
        ]
    if args.fetch:
        CACHE.mkdir(parents=True, exist_ok=True)
        with ThreadPoolExecutor(5) as pool:
            list(pool.map(fetch_signal, rows))
    hours = (
        [2, 8]
        if args.stage == "train"
        else [json.loads((HERE / "train.json").read_text())["choice"]]
    )
    if args.stage == "all" and hours != [8]:
        raise ValueError("Continuous validation requires the frozen 8-hour rule")
    tapes = None
    archive = HERE / "exit-tapes.json.gz"
    if not args.fetch and archive.exists():
        with gzip.open(archive, "rt") as source:
            archived = json.load(source)["entries"]
        if all(row["slug"] in archived for row in rows):
            tapes = archived
    trials = {
        str(h): [evaluate(rows, h, x, tapes=tapes) for x in (1, 0.25)] for h in hours
    }
    if args.stage == "all":
        for sim in trials["8"]:
            winners = [r for r in sim["records"] if r["net"] > 0]
            best = max(winners, key=lambda r: r["net"]) if winners else None
            sim["largest_win"] = (
                {k: best[k] for k in ("date", "slug", "net")} if best else None
            )
            sim["net_without_largest_win"] = round(
                sum(r["net"] for r in sim["records"] if r is not best), 5
            )
            sim["starting_cash"] = 100.0
            sim["ending_cash"] = round(100 + sim["net"], 5)
    eligible = [h for h in hours if min(s["fills"] for s in trials[str(h)]) >= 3]
    best = (
        max(eligible, key=lambda h: (min(s["lower"] for s in trials[str(h)]), -h))
        if eligible
        else 8
    )
    if all(min(s["lower"] for s in trials[str(h)]) < 0 for h in eligible):
        best = 8
    result = dict(choice=best, trials=trials)
    if args.stage == "all":
        result.update(
            includes_development_period=True,
            account_mode="continuous",
            signal_dates=len({r["date"] for r in rows}),
            first_signal_date=rows[0]["date"] if rows else None,
            last_signal_date=rows[-1]["date"] if rows else None,
        )
    (HERE / (args.stage + ".json")).write_text(json.dumps(result, indent=2) + "\n")
    for h, sims in trials.items():
        print(h, [{k: v for k, v in s.items() if k != "records"} for s in sims])


if __name__ == "__main__":
    main()
