"""Five-minute observations of the BTC New York noon settlement contract."""

from __future__ import annotations

import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from .tail_market import (
    BINANCE,
    GAMMA,
    NY,
    SCALE,
    PublicFeed,
    entry_quantity,
    ladder,
    period,
    public_json,
)
from .tail_quotes import market_books, quoted_strikes

INTERVAL = 300
DAYS = 365
# Market inputs and the simulated placement must come from the start of this observation.
ENTRY_GRACE = 90
SELECTION = "all_strikes_v1"
MIN_PRICE = 30_000   # microdollars per share
MAX_PRICE = 70_000
MIN_EDGE = 30_000


def upcoming(slot):
    day = datetime.fromtimestamp(slot, NY).date()
    p = period(day)
    if p["end"] <= slot:
        p = period(day + timedelta(days=1))
    return {**p, "cut": slot}


def sample_times(p):
    end = p["end"]
    horizon = end - p["cut"]
    day = datetime.fromtimestamp(end, NY).date()
    pairs = []
    while len(pairs) < DAYS:
        day -= timedelta(days=1)
        past_end = period(day)["end"]
        if past_end <= p["cut"]:
            pairs.append((past_end - horizon, past_end))
    return pairs


def close_bars(first, last):
    """Fetch complete five-minute bars indexed by the instant *after* their last trade."""
    n = (last - first) // INTERVAL + 1
    if not 1 <= n <= 1000:
        raise ValueError("请求的五分钟 K 线区间无效")
    data = public_json(
        BINANCE + "/klines",
        {
            "symbol": "BTCUSDT",
            "interval": "5m",
            "startTime": (first - INTERVAL) * 1000,
            "endTime": last * 1000 - 1,
            "limit": n,
        },
    )
    if len(data) != n:
        raise ValueError("币安五分钟收盘价尚未补齐")
    rows = []
    for i, bar in enumerate(data):
        t = first + i * INTERVAL
        price = float(bar[4])
        if (
            bar[0] != (t - INTERVAL) * 1000
            or bar[6] != t * 1000 - 1
            or not math.isfinite(price)
            or price <= 0
        ):
            raise ValueError("币安五分钟 K 线时间或价格无效")
        rows.append((t, price))
    return rows


def fill_closes(db, first, last, reader=close_bars):
    # Persist complete batches so interrupted warm-up resumes without replaying the whole year.
    low, high, count = db.execute(
        "SELECT min(at),max(at),count(*) FROM closes WHERE at BETWEEN ? AND ?",
        (first, last),
    ).fetchone()
    if count and high - low != (count - 1) * INTERVAL:
        dates = {
            r[0]
            for r in db.execute(
                "SELECT at FROM closes WHERE at BETWEEN ? AND ?", (first, last)
            )
        }
        missing = (t for t in range(first, last + 1, INTERVAL) if t not in dates)
    elif count:
        from itertools import chain

        missing = chain(
            range(first, low, INTERVAL), range(high + INTERVAL, last + 1, INTERVAL)
        )
    else:
        missing = range(first, last + 1, INTERVAL)
    batches = []
    for t in missing:
        if (
            batches
            and t == batches[-1][1] + INTERVAL
            and t - batches[-1][0] < 1000 * INTERVAL
        ):
            batches[-1][1] = t
        else:
            batches.append([t, t])
    if batches:
        with ThreadPoolExecutor(max_workers=3) as pool:
            for rows in pool.map(lambda span: reader(*span), batches):
                with db:
                    db.executemany("INSERT OR IGNORE INTO closes VALUES (?,?)", rows)
        with db:
            db.execute("DELETE FROM closes WHERE at<?", (last - 369 * 86400,))


def horizon_history(db, p, reader=close_bars):
    pairs = sample_times(p)
    needed = sorted({p["cut"], *(t for pair in pairs for t in pair)})
    fill_closes(db, needed[0], needed[-1], reader)
    # Small batches also work with SQLite builds that allow only 999 bind parameters.
    keys = ",".join("?" for _ in needed)
    values = dict(
        db.execute(f"SELECT at,price FROM closes WHERE at IN ({keys})", needed)
    )
    if len(values) != len(needed):
        raise ValueError("历史对照区间缺少收盘价")
    return values[p["cut"]], [values[b] / values[a] for a, b in pairs]


def select_intraday(markets, books, history, spot):
    rows = quoted_strikes(markets, books, history, spot)
    samples = len(history)
    eligible = []
    in_band = []
    for row in rows:
        book = books.get(row["token"])
        if not book:
            row["screen_reason"] = "缺有效双边报价"
            continue
        bid, ahead = book["bids"][0]
        ask = book["asks"][0][0]
        # Twice the midpoint in integer units keeps half-ticks and the exact edge boundary.
        twice_mid = bid + ask
        mid_edge = 2 * row["hits"] * SCALE - samples * twice_mid
        bid_edge = row["hits"] * SCALE - samples * bid
        row.update(mid_edge_pp=100 * mid_edge / (2 * samples * SCALE),
                   bid_edge_pp=100 * bid_edge / (samples * SCALE),
                   source_ms=book["source_ms"], received_ms=book["received_ms"],
                   tick=book["tick"], minimum=book["minimum"], ahead=ahead)
        if not 2 * MIN_PRICE <= twice_mid <= 2 * MAX_PRICE:
            row["screen_reason"] = "参考价在 3～7 美分之外"
            continue
        in_band.append(row)
        if not MIN_PRICE <= bid <= MAX_PRICE:
            row["screen_reason"] = "挂买价在 3～7 美分之外"
        elif bid % book["tick"]:
            row["screen_reason"] = "挂买价不符合盘口价格单位"
        elif entry_quantity(bid) < book["minimum"]:
            row["screen_reason"] = "$5 不够挂到市场要求的最少份额"
        elif mid_edge < 2 * samples * MIN_EDGE or bid_edge < samples * MIN_EDGE:
            row["screen_reason"] = "历史频率高出报价不足 3 个百分点"
        else:
            row["screen_reason"] = ""
            eligible.append(((-mid_edge, abs(twice_mid - 100_000), row["strike"]), row))
    eligible.sort(key=lambda item: item[0])
    for rank, (_, row) in enumerate(eligible, 1):
        row["rank"] = rank
    if eligible:
        return rows, eligible[0][1], ""
    if not in_band:
        return rows, None, "有参考价的目标中，没有 3～7 美分的合约"
    reasons = {r["screen_reason"] for r in in_band}
    why = reasons.pop() if len(reasons) == 1 else "均未满足挂单条件"
    return rows, None, f"价带内 {len(in_band)} 档，{why}"


class IntradayFeed(PublicFeed):
    def scan_slot(self, db, p):
        spot, history = horizon_history(db, p)
        event = public_json(GAMMA + "/events/slug/" + p["event"])
        markets = ladder(event, p)
        if not markets:
            raise ValueError("官方尚无本期可交易的日度合约")
        books = market_books(markets)
        rows, chosen, reason = select_intraday(markets, books, history, spot)
        view = {
            **p,
            "formal": True,
            "at": time.time(),
            "spot": spot,
            "spot_at": p["cut"],
            "samples": len(history),
            "selection_policy": SELECTION,
            "horizon": p["end"] - p["cut"],
            "strikes": rows,
            "chosen": chosen,
            "reason": reason,
        }
        return view, books.get(chosen["token"]) if chosen else None
