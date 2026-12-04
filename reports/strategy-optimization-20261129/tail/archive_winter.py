"""Predeclared independent 2026-Q1 validation, with the locked eight-hour TAIL rule.

Every NY daily expiry Jan 1 through March 31 is considered, including March's
DST change. The production cut is exactly 24 h before NY noon. The same
one-year BTC return estimator, reference price and simulated quantity/limits as
patient.py are used. The same independent $100 account runs across the quarter.
First fix the universe and quotes, then recover token-specific trades for selected
markets. Missing or incomplete evidence is reported separately.
"""

from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import gzip
import json
import re
import subprocess
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import extend_inputs as original
import patient
from polybot2other.tail_market import close_history, period

HERE = Path(__file__).resolve().parent
CACHE = HERE.parents[2] / "data/backtest-cache/optimization-20261129/tail-winter"
CACHE.mkdir(exist_ok=True, parents=True)
DAYS = [date(2026, 1, 1) + timedelta(days=n) for n in range(90)]
assert DAYS[-1] == date(2026, 3, 31)
NY = ZoneInfo("America/New_York")
original.CACHE = CACHE
patient.CACHE = CACHE


def fetch_event(d):
    main = d.strftime("bitcoin-above-on-%B-").lower() + str(d.day)
    errors = []
    for slug in (main, main + "-2026"):
        f = CACHE / (d.isoformat() + "-event-" + slug + ".json")
        url = "https://gamma-api.polymarket.com/events/slug/" + slug
        if f.exists():
            raw = json.loads(f.read_text())
        else:
            try:
                response = subprocess.run(
                    [
                        "curl",
                        "-fsSL",
                        "--compressed",
                        "--connect-timeout",
                        "7",
                        "--max-time",
                        "18",
                        "--retry",
                        "2",
                        url,
                    ],
                    capture_output=True,
                    check=True,
                )
                raw = json.loads(response.stdout)
                f.write_bytes(response.stdout)
            except (subprocess.CalledProcessError, ValueError):
                # A filtered list differentiates a missing slug from transport failure.
                params = urlencode(dict(closed="true", slug=slug))
                try:
                    items = original.get(
                        d.isoformat() + "-list-" + slug,
                        "https://gamma-api.polymarket.com/events?" + params,
                    )
                    raw = next((e for e in items if e["slug"] == slug), None)
                except (subprocess.CalledProcessError, ValueError, KeyError) as exc:
                    errors.append(
                        [
                            slug,
                            f"official slug and filtered list unavailable: {type(exc).__name__}",
                        ]
                    )
                    continue
                if raw is None:
                    errors.append(
                        [
                            slug,
                            "no closed event returned by official exact slug listing",
                        ]
                    )
                    continue
        target = period(d)
        if raw.get("slug") == slug and original.unix(raw["endDate"]) == target["end"]:
            return raw, errors
        errors.append([slug, "event timestamp mismatch"])
    return None, errors


def event_terms(d):
    event, errors = fetch_event(d)
    if event is None:
        return [], {}, {"event_errors": errors}
    target = period(d)
    expiry = target["end"]
    cut = target["cut"]
    assert (
        datetime.fromtimestamp(expiry, NY).hour == 12
        and original.unix(event["endDate"]) == expiry
    )
    skipped = Counter()
    rows = []
    terms = {}
    for m in event["markets"]:
        title = m["question"]
        if not re.search(r"bitcoin be above", title, re.I):
            skipped["different contract"] += 1
            continue
        description = m["description"].lower()
        if not all(
            s in description
            for s in ("binance", "btc/usdt", "1 minute", "12:00", "close")
        ):
            skipped["unverified fixing rule"] += 1
            continue
        if not m.get("conditionId"):
            skipped["missing condition ID"] += 1
            continue
        if (
            not m.get("acceptingOrdersTimestamp")
            or original.unix(m["endDate"]) != expiry
        ):
            skipped["missing opening time or mismatching expiry"] += 1
            continue
        opened = original.unix(m["acceptingOrdersTimestamp"])
        closed = original.unix(m["closedTime"]) if m.get("closedTime") else None
        if opened > cut or (closed and closed <= cut):
            skipped["outside opening interval"] += 1
            continue
        outcomes = json.loads(m["outcomes"])
        tokens = json.loads(m["clobTokenIds"])
        assert len(tokens) == 2 and set(outcomes) == {"Yes", "No"}
        idx = outcomes.index("No")
        label = json.loads(m["outcomePrices"])[idx]
        pay = (
            int(label)
            if m.get("umaResolutionStatus") == "resolved"
            and m.get("closed") is True
            and label in ("0", "1")
            else None
        )
        strike = int(re.search(r"\$([\d,]+)", title)[1].replace(",", ""))
        rows.append(
            dict(
                family="daily",
                date=str(d),
                event=event["slug"],
                slug=m["slug"],
                token=tokens[idx],
                cut=cut,
                strike=strike,
                pay=pay,
                opened=opened,
                closed=closed,
                condition=m["conditionId"],
            )
        )
        terms[m["slug"]] = m
    return (
        rows,
        terms,
        {"event_slug": event["slug"], "excluded_market_counts": dict(skipped)},
    )


def fine_quote(r):
    # The CLOB archive returns timestamped price-chart observations. Leave a full
    # fidelity interval before decision time, even for a point timestamped at its end.
    cut = r["cut"]
    params = urlencode(
        dict(market=r["token"], startTs=cut - 14400, endTs=cut - 1, fidelity=1)
    )
    url = "https://clob.polymarket.com/prices-history?" + params
    history = original.get(f"clob-fine-{cut}-{r['token']}", url)["history"]
    eligible = [p for p in history if cut - 14400 <= int(p["t"]) <= cut - 60]
    if not eligible:
        return dict(r, report="no_price")
    selected = max(eligible, key=lambda x: int(x["t"]))
    return dict(r, report="usable", p=selected["p"], qts=int(selected["t"]), width=60)


def capture_price(r, *, fine=False):
    try:
        x = fine_quote(r) if fine else original.quote(r)
        if x["report"] == "usable":
            assert (
                x["qts"] <= r["cut"]
                and x["width"] >= 0
                and x["qts"] + x["width"] <= r["cut"]
                and 0 <= float(x["p"]) <= 1
            )
        return x
    except Exception as exc:
        return dict(r, report="request_error", error=str(exc))


def get_bars(hour):
    params = urlencode(
        dict(
            symbol="BTCUSDT",
            interval="1d",
            timeZone=str(24 - hour),
            startTime=original.unix("2024-12-20T00:00:00Z") * 1000,
            endTime=original.unix("2026-04-01T00:00:00Z") * 1000 - 1,
            limit=1000,
        )
    )
    bars = original.get(
        f"binance-winter-utc{hour}",
        "https://data-api.binance.vision/api/v3/klines?" + params,
    )
    return [[r[0], r[4], r[6]] for r in bars]


def write_gzip(path, data):
    temp = path.with_suffix(".tmp")
    with (
        temp.open("wb") as raw,
        gzip.GzipFile(fileobj=raw, filename="", mode="wb", mtime=0) as out,
    ):
        out.write(json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode())
    temp.replace(path)


def capture(fine=False):
    from functools import partial

    name = "winter-fine" if fine else "winter"
    print("Collecting", str(DAYS[0]), "through", str(DAYS[-1]), flush=True)
    with ThreadPoolExecutor(16) as pool:
        day_data = list(pool.map(event_terms, DAYS))
    rows = [r for bucket, _, _ in day_data for r in bucket]
    terms = {s: m for _, markets, _ in day_data for s, m in markets.items()}
    assert len(rows) == len(terms) == len({r["condition"] for r in rows})
    print("Discovered", len(rows), "eligible contracts", flush=True)
    dates = {str(d): x for d, (_, _, x) in zip(DAYS, day_data, strict=True)}
    bars = {str(hour): get_bars(hour) for hour in [16, 17]}
    for day in DAYS:
        cut = period(day)["cut"]
        hour = datetime.fromtimestamp(cut, timezone.utc).hour
        candles = [
            [t, None, None, None, px, None, end] for t, px, end in bars[str(hour)]
        ]
        close_history(candles, cut)
    with ThreadPoolExecutor(24) as pool:
        prices = []
        for i, x in enumerate(pool.map(partial(capture_price, fine=fine), rows), 1):
            prices.append(x)
            if i % 150 == 0:
                print("price history", i, "/", len(rows), flush=True)
    prices.sort(key=lambda x: (x["cut"], x["slug"]))
    frozen = HERE / f"{name}-input.json.gz"
    source = (
        "Official CLOB prices-history, fidelity=1 minute, four-hour window; "
        "last chart observation with a full 60-second guard before cutoff."
        if fine
        else "Official Data API v2 prices-history, as_of=cut-1, only completed buckets starting in the previous four hours."
    )
    data = {"bars": bars, "quotes": prices, "tapes": {}, "chart_source": source}
    decision_input = CACHE / f"{name}-pending-quotes.json.gz"
    write_gzip(decision_input, data)
    signals = patient.reference_signals(decision_input)
    import hashlib

    def get(url):
        if url.startswith("https://gamma-api.polymarket.com/markets/slug/"):
            slug = url.rsplit("/", 1)[1]
            return terms[slug]
        return original.get("public-" + hashlib.sha256(url.encode()).hexdigest(), url)

    patient.get = get

    def tape(r):
        if r["pay"] is None or r["closed"] is None:
            return r["slug"], None, "unresolved or missing official close timestamp"
        try:
            patient.fetch_signal(r)
            return (
                r["slug"],
                json.loads((CACHE / (r["slug"] + ".json")).read_text()),
                None,
            )
        except Exception as exc:
            return r["slug"], None, str(exc)

    print("Selected", len(signals), "signals, fetching full sell tapes", flush=True)
    with ThreadPoolExecutor(8) as ex:
        evidence = list(ex.map(tape, signals))
    data["tapes"] = {s: t for s, t, reason in evidence if t is not None}
    data["tape_exclusions"] = {s: reason for s, _, reason in evidence if reason}
    write_gzip(frozen, data)
    selected = {r["date"]: r["slug"] for r in signals}
    for d in DAYS:
        day = str(d)
        pr = [r for r in prices if r["date"] == day]
        dates[day].update(
            eligible=len(pr),
            price_status=dict(Counter(r["report"] for r in pr)),
            selected=selected.get(day),
        )
        if not pr:
            why = "no eligible contracts at cutoff"
        elif any(r["report"] == "request_error" for r in pr):
            why = "incomplete price requests"
        elif not any(r["report"] == "usable" for r in pr):
            why = "no completed fresh price buckets"
        elif day not in selected:
            why = "no qualifying rule signal"
        elif selected[day] not in data["tapes"]:
            why = "unverified sell tape or official result"
        else:
            why = "selected with complete tape"
        dates[day]["status"] = why
    coverage = {
        "chart_source": source,
        "price_usage": "Signal reference only. Chart observations never certify a fill. For the legacy CLOB endpoint the archive API documents t,p without guaranteeing a trade, midpoint or executable ask on each recorded timestamp.",
        "sources": {
            "gamma_events": "https://gamma-api.polymarket.com/events",
            "binance_btcusdt": "https://data-api.binance.vision/api/v3/klines",
            "data_api_spec": "https://data-api.polymarket.com/v2/openapi.json",
            "clob_chart": "https://docs.polymarket.com/api-reference/markets/get-prices-history",
            "display_price": "https://docs.polymarket.com/concepts/prices-orderbook",
            "matched_sells": "https://data-api.polymarket.com/v2/trades",
        },
        "first": str(DAYS[0]),
        "last": str(DAYS[-1]),
        "dates": len(DAYS),
        "event_days": sum("event_slug" in x for x in dates.values()),
        "eligible_markets": len(prices),
        "usable_market_days": sum(
            bool(vals["price_status"].get("usable")) for vals in dates.values()
        ),
        "complete_one_year_return_checks": len(DAYS),
        "bar_counts": {s: len(v) for s, v in bars.items()},
        "cutoffs_utc_hour": dict(
            Counter(
                datetime.fromtimestamp(period(d)["cut"], timezone.utc).hour
                for d in DAYS
            )
        ),
        "price_states": dict(Counter(x["report"] for x in prices)),
        "date_status": dict(Counter(x["status"] for x in dates.values())),
        "official_market_labels": sum(x["pay"] is not None for x in prices),
        "signal_count": len(signals),
        "tapes": len(data["tapes"]),
        "tape_exclusions": data["tape_exclusions"],
        "calendar": dates,
    }
    (HERE / f"{name}-coverage.json").write_text(
        json.dumps(coverage, indent=2, ensure_ascii=False) + "\n"
    )


def offline(fine=False):
    name = "winter-fine" if fine else "winter"
    import tempfile

    frozen = HERE / f"{name}-input.json.gz"
    with gzip.open(frozen, "rt") as handle:
        data = json.load(handle)
    signals = patient.reference_signals(frozen)
    assert set(data["tapes"]) | set(data["tape_exclusions"]) == {
        r["slug"] for r in signals
    }
    rows = [r for r in signals if r["slug"] in data["tapes"]]
    choice = json.loads((HERE / "train.json").read_text())["choice"]
    assert choice == 8
    with tempfile.TemporaryDirectory() as temp:
        previous = patient.CACHE
        try:
            patient.CACHE = Path(temp)
            for slug, used in data["tapes"].items():
                (patient.CACHE / (slug + ".json")).write_text(json.dumps(used))
            sims = [patient.evaluate(rows, choice, share) for share in (1, 0.25)]
        finally:
            patient.CACHE = previous
    for case in sims:
        case["starting_cash"] = 100.0
        case["ending_cash"] = round(100 + case["net"], 5)
        largest = max((r["net"] for r in case["records"]), default=0)
        case["net_without_largest_win"] = round(case["net"] - max(0, largest), 5)
    output = {
        "choice": 8,
        "from": str(DAYS[0]),
        "through": str(DAYS[-1]),
        "calendar_days": 90,
        "all_signals": len(signals),
        "verified_tapes": len(rows),
        "tape_exclusions": data["tape_exclusions"],
        "trials": {"8": sims},
    }
    (HERE / f"{name}.json").write_text(json.dumps(output, indent=2) + "\n")
    print(
        [
            (
                s["orders"],
                s["fills"],
                s["winning_fills"],
                s["net"],
                s["lower"],
                s["upper"],
            )
            for s in sims
        ]
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument(
        "--fine",
        action="store_true",
        help="use separate minute-resolution official CLOB chart sensitivity",
    )
    args = parser.parse_args()
    if args.fetch:
        capture(fine=args.fine)
    offline(fine=args.fine)
