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
    ladder,
    period,
    public_json,
)
from .tail_quotes import market_books, rank_books

INTERVAL = 300
DAYS = 365
# Market inputs and the simulated placement must come from the start of this observation.
ENTRY_GRACE = 90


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


class IntradayFeed(PublicFeed):
    def scan_slot(self, db, p):
        spot, history = horizon_history(db, p)
        event = public_json(GAMMA + "/events/slug/" + p["event"])
        markets = ladder(event, p)
        if not markets:
            raise ValueError("官方尚无本期可交易的日度合约")
        books = market_books(markets)
        rows, chosen, reason = rank_books(markets, books, history, spot)
        if chosen and not reason:
            if not 0.03 <= chosen["bid"] <= 0.07:
                reason = "当前可挂买价超出 3～7 美分"
            elif chosen["hits"] * SCALE < len(history) * (
                books[chosen["token"]]["bids"][0][0] + 30000
            ):
                reason = "历史频率领先挂买价不足 3 个百分点"
        view = {
            **p,
            "formal": True,
            "at": time.time(),
            "spot": spot,
            "spot_at": p["cut"],
            "samples": len(history),
            "horizon": p["end"] - p["cut"],
            "strikes": rows,
            "chosen": chosen,
            "reason": reason,
        }
        return view, books.get(chosen["token"]) if chosen else None
