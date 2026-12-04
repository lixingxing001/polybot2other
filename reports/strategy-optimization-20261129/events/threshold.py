"""Pre-registered BTC daily range-event replay. Signals and final labels are separate files."""

import argparse
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from math import erf, log, sqrt
from pathlib import Path
import re
from statistics import stdev
from urllib.parse import urlencode
import subprocess

from pair_replay import AMOUNT, DATES, MICRO, arrival, cost, valid

BASE = Path(__file__).resolve().parent
FROZEN = BASE / "threshold-input.json"
INTENTS = BASE / "threshold-intents.json"
LABELS = BASE / "threshold-outcomes.json"


def get(url):
    return json.loads(
        subprocess.check_output(
            ["curl", "-fsSL", "--max-time", "20", "--retry", "2", url]
        )
    )


def bars(start, end, interval):
    params = urlencode(
        dict(
            symbol="BTCUSDT",
            interval=interval,
            startTime=start,
            endTime=end,
            limit=1000,
        )
    )
    raw = get("https://data-api.binance.vision/api/v3/klines?" + params)
    return [(int(x[6]), float(x[4])) for x in raw if int(x[6]) <= end]


def capture(date):
    day = datetime.fromisoformat(date).replace(tzinfo=timezone.utc)
    start = int(day.timestamp() * 1000)
    slug = f"bitcoin-above-on-{day:%B}-{day.day}-{day.year}".lower()
    event = get("https://gamma-api.polymarket.com/events/slug/" + slug)
    assert event["slug"] == slug
    markets = []
    for m in event["markets"]:
        text = m["description"]
        assert (
            "Binance 1 minute candle for BTC/USDT 12:00" in text
            and 'final "Close" price higher' in text
        )
        expiry = (
            int(
                datetime.fromisoformat(m["endDate"].replace("Z", "+00:00")).timestamp()
                * 1000
            )
            + 59_999
        )
        assert expiry == start + 16 * 3_600_000 + 59_999
        market = {
            "condition": m["conditionId"],
            "slug": m["slug"],
            "min_size": m["orderMinSize"],
            "strike": float(
                re.search(r"above \$([\d,]+)", m["question"])[1].replace(",", "")
            ),
            "end_ms": expiry,
            "directions": dict(
                zip(json.loads(m["clobTokenIds"]), json.loads(m["outcomes"]))
            ),
        }
        assert set(market["directions"].values()) == {"Yes", "No"}
        markets.append(market)
    days = bars(start - 62 * 86_400_000, start - 1, "1d")
    minutes = bars(start - 120_000, start + 3_600_000 - 1, "1m")
    assert len(days) >= 61 and len(minutes) == 62
    return date, {"slug": slug, "markets": markets, "days": days, "minutes": minutes}


def evaluate(date, inp, cache):
    import duckdb

    db = duckdb.connect(str(cache / ("day" + date[-2:] + ".duckdb")), read_only=True)
    minutes = [row[0] for row in inp["minutes"]]
    days = inp["days"][-61:]
    assert all(b[0] - a[0] == 86_400_000 for a, b in zip(days, days[1:]))
    assert all(b - a == 60_000 for a, b in zip(minutes, minutes[1:]))
    sigma = stdev(log(b[1] / a[1]) for a, b in zip(days, days[1:]))
    signals = []
    nbooks = npriced = eligible = 0
    for m in inp["markets"]:
        books = db.execute(
            """SELECT token, rx, src, bid, ask, enough FROM books WHERE market=?
                ORDER BY rx, src, token""",
            [m["condition"]],
        ).fetchall()
        nbooks += len(books)
        for i, b in enumerate(books):
            token, rx, src, bid, ask, _ = b
            side = m["directions"][token]
            if (
                not valid(b)
                or not 8000 <= ask < 9700
                or ask - bid > 200
                or AMOUNT < m["min_size"]
            ):
                continue
            npriced += 1
            latest = bisect_right(minutes, rx) - 1
            assert latest >= 0 and rx - minutes[latest] <= 60_000 and days[-1][0] <= rx
            spot = inp["minutes"][latest][1]
            stressed = spot * (0.995 if side == "Yes" else 1.005)
            sd = 1.25 * sigma * sqrt((m["end_ms"] - rx) / 86_400_000)
            yes = (1 + erf(log(stressed / m["strike"]) / (sd * sqrt(2)))) / 2
            conservative = yes if side == "Yes" else 1 - yes
            if conservative - cost(ask) / (AMOUNT * MICRO) < 0.02:
                continue
            eligible += 1
            at, exchange_ts, fill = arrival(books[i + 1 :], token, rx, src, ask)
            signals.append(
                dict(
                    condition=m["condition"],
                    slug=m["slug"],
                    side=side,
                    token=token,
                    signal=rx,
                    src=src,
                    limit=ask / 10000,
                    bid=bid / 10000,
                    last_spot=spot,
                    spot_time=minutes[latest],
                    daily_sigma=sigma,
                    probability_stressed=conservative,
                    confirmed_at=at,
                    arrival_source=exchange_ts,
                    confirmed_price=fill / 10000,
                    shares=AMOUNT if fill else 0,
                    cost_micro=cost(fill),
                    fee_micro=cost(fill) - AMOUNT * fill * 100,
                )
            )
            break
    signals.sort(key=lambda x: (x["signal"], x["condition"]))
    return {
        "date": date,
        "target_markets": len(inp["markets"]),
        "books": nbooks,
        "price_spread_qualified_checks": npriced,
        "eligible_threshold_markets": eligible,
        "first_intent": signals[0] if signals else None,
    }


def capture_labels(intents):
    labels = {}
    for obj in intents:
        r = obj["first_intent"]
        if not r or not r["shares"]:
            continue
        m = get("https://gamma-api.polymarket.com/markets/slug/" + r["slug"])
        assert (
            m["conditionId"] == r["condition"]
            and m["closed"]
            and m["umaResolutionStatus"] == "resolved"
        )
        outcomes = dict(
            zip(
                json.loads(m["clobTokenIds"]),
                map(float, json.loads(m["outcomePrices"])),
            )
        )
        assert sorted(outcomes.values()) in ([0, 1], [0.5, 0.5])
        labels[r["condition"]] = dict(
            slug=r["slug"],
            closed=m["closed"],
            umaResolutionStatus=m["umaResolutionStatus"],
            outcomes=outcomes,
        )
    LABELS.write_text(json.dumps(labels, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture-input", action="store_true")
    parser.add_argument("--replay-cache", type=Path)
    parser.add_argument("--capture-labels", action="store_true")
    args = parser.parse_args()
    if args.capture_input:
        with ThreadPoolExecutor(max_workers=3) as pool:
            inputs = dict(pool.map(capture, DATES))
        FROZEN.write_text(json.dumps(inputs, indent=2) + "\n")
        return
    if args.replay_cache:
        inputs = json.loads(FROZEN.read_text())
        rows = [evaluate(date, inputs[date], args.replay_cache) for date in DATES]
        INTENTS.write_text(json.dumps(rows, indent=2) + "\n")
        return
    cases = json.loads(INTENTS.read_text())
    if args.capture_labels:
        capture_labels(cases)
    labels = json.loads(LABELS.read_text())
    for case in cases:
        order = case["first_intent"]
        case["after_fee_pnl"] = 0.0
        if order and order["shares"]:
            payout = labels[order["condition"]]["outcomes"][order["token"]]
            case["official_payout"] = payout
            case["after_fee_pnl"] = (
                order["shares"] * payout - order["cost_micro"] / MICRO
            )
    print(
        json.dumps(
            {"days": cases, "net": sum(c["after_fee_pnl"] for c in cases)}, indent=2
        )
    )


if __name__ == "__main__":
    main()
