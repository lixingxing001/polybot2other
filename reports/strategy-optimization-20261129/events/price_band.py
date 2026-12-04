"""Replay the forward 80–90c benchmark on predeclared all-market archive hours."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
import re
from urllib.parse import urlencode
from pair_replay import AMOUNT, DATES, MICRO, arrival, cost
from threshold import get

BASE = Path(__file__).resolve().parent
BOOKS = BASE / "band-books.json"
META = BASE / "band-metadata.json"
ORDERS = BASE / "band-orders.json"
LABELS = BASE / "band-official.json"


def dump(path, obj):
    path.write_text(json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n")


def load(path):
    return json.loads(path.read_text())


def capture(cache, date):
    import duckdb

    db = duckdb.connect(str(cache / ("day" + date[-2:] + ".duckdb")), read_only=True)
    seeds = db.execute("""SELECT market, token, rx, src, bid, ask FROM (SELECT *, row_number() OVER
        (PARTITION BY market ORDER BY rx,src,token) AS first_seen FROM books WHERE ask>=8000 AND ask<9000
        AND enough AND bid>0 AND ask>bid AND ask-bid<=200 AND rx-src BETWEEN 0 AND 1000)
        WHERE first_seen=1 ORDER BY rx,market LIMIT 120""").fetchall()
    rows = []
    for market, token, rx, src, bid, ask in seeds:
        prices = db.execute(
            """SELECT token, rx, src, bid, ask, enough FROM books
            WHERE market=? AND token=? AND rx>=? AND rx<=? ORDER BY rx, src""",
            [market, token, rx + 1000, rx + 10_000],
        ).fetchall()
        at, source2, px2 = arrival(prices, token, rx, src, ask)
        rows.append(
            dict(
                m=market,
                t=token,
                signal=rx,
                source=src,
                bid=bid,
                limit=ask,
                arrival_ms=at,
                arrival_source=source2,
                price=px2,
            )
        )
    return rows


def gamma(conditions, labels):
    fields = (
        ("closed", "umaResolutionStatus", "outcomePrices", "clobTokenIds")
        if labels
        else ("slug", "endDate", "createdAt", "orderMinSize", "category", "event")
    )

    def batch(chunk):
        params = [("condition_ids", cond) for cond in chunk] + [("limit", len(chunk))]
        markets = []
        for closed in ("true", "false"):
            markets.extend(
                get(
                    "https://gamma-api.polymarket.com/markets?"
                    + urlencode(params + [("closed", closed)])
                )
            )
        result = {}
        for x in markets:
            assert x["conditionId"] in chunk
            if not labels:
                events = x.get("events") or []
                x["event"] = events[0].get("slug") if len(events) == 1 else None
                x["category"] = (
                    x.get("category")
                    or (events[0].get("category") if len(events) == 1 else None)
                    or "unclassified"
                )
            result[x["conditionId"]] = {f: x.get(f) for f in fields}
        return result

    chunks = [conditions[i : i + 16] for i in range(0, len(conditions), 16)]
    with ThreadPoolExecutor(max_workers=5) as pool:
        out = {m: x for result in pool.map(batch, chunks) for m, x in result.items()}
    return out


def stamp(raw):
    if not raw:
        return None
    normalized = re.sub(r"\.(\d+)", lambda match: "." + match[1][:6].ljust(6, "0"), raw)
    normalized = re.sub(r"([+-]\d{2})$", r"\1:00", normalized)
    return int(
        datetime.fromisoformat(normalized.replace("Z", "+00:00")).timestamp() * 1000
    )


def simulate(rows, metadata):
    attempts = []
    seen = set()
    category = Counter()
    pending = []
    reasons = Counter()
    total = 0
    for q in rows:
        m = metadata.get(q["m"])
        if (
            not m
            or not m.get("event")
            or not stamp(m["createdAt"])
            or not stamp(m["endDate"])
        ):
            reasons["missing_metadata"] += 1
            continue
        if (
            stamp(m["createdAt"]) > q["signal"]
            or not 0 < stamp(m["endDate"]) - q["signal"] <= 7 * 86_400_000
        ):
            reasons["lifetime_or_horizon"] += 1
            continue
        if m["orderMinSize"] is None or float(m["orderMinSize"]) > AMOUNT:
            reasons["minimum"] += 1
            continue
        if m["event"] in seen:
            reasons["repeat_event"] += 1
            continue
        seen.add(m["event"])
        for until, cat, release in pending[:]:
            if until <= q["signal"]:
                category[cat] -= release
                total -= release
                pending.remove((until, cat, release))
        cat = m["category"]
        reserve = cost(q["limit"])
        if category[cat] + reserve > 20 * MICRO or total + reserve > 80 * MICRO:
            reasons["budget"] += 1
            continue
        category[cat] += reserve
        total += reserve
        net = cost(q["price"])
        pending.append((q["arrival_ms"], cat, reserve - net))
        attempts.append(dict(**q, slug=m["slug"], category=cat, paid=net))
    return {
        "candidate_markets": len(rows),
        "reasons": dict(reasons),
        "attempts": attempts,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--books", type=Path)
    parser.add_argument("--metadata", action="store_true")
    parser.add_argument("--orders", action="store_true")
    parser.add_argument("--labels", action="store_true")
    args = parser.parse_args()
    if args.books:
        dump(BOOKS, {d: capture(args.books, d) for d in DATES})
        return
    archive = load(BOOKS)
    if args.metadata:
        dump(
            META,
            gamma(sorted({q["m"] for rows in archive.values() for q in rows}), False),
        )
        return
    if args.orders:
        metadata = load(META)
        dump(ORDERS, {d: simulate(archive[d], metadata) for d in DATES})
        return
    accounts = load(ORDERS)
    fills = sorted(
        {o["m"] for a in accounts.values() for o in a["attempts"] if o["price"]}
    )
    if args.labels:
        dump(LABELS, gamma(fills, True))
    labels = load(LABELS)
    output = []
    for day, account in accounts.items():
        filled = closed = profit = spent = fees = pending = 0
        for r in account["attempts"]:
            if not r["price"]:
                continue
            filled += 1
            spent += r["paid"]
            fees += r["paid"] - AMOUNT * r["price"] * 100
            m = labels.get(r["m"])
            if m and m["closed"] and m["umaResolutionStatus"] == "resolved":
                tokens = json.loads(m["clobTokenIds"])
                prices = list(map(float, json.loads(m["outcomePrices"])))
                assert sorted(prices) in ([0, 1], [0.5, 0.5]) and len(tokens) == len(
                    prices
                )
                closed += 1
                profit += (
                    round(AMOUNT * MICRO * dict(zip(tokens, prices))[r["t"]])
                    - r["paid"]
                )
            else:
                pending += r["paid"]
        output.append(
            dict(
                day=day,
                examined=account["candidate_markets"],
                excluded=account["reasons"],
                attempts=len(account["attempts"]),
                filled=filled,
                closed=closed,
                spent=spent / MICRO,
                fees=fees / MICRO,
                official_net=profit / MICRO,
                pending=pending / MICRO,
                total_pnl_bounds=[
                    (profit - pending) / MICRO,
                    (profit + AMOUNT * MICRO * (filled - closed) - pending) / MICRO,
                ],
            )
        )
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
