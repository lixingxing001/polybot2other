"""Public, read-only three-second quote snapshots for BTC daily contracts."""

from __future__ import annotations

import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import InvalidOperation
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .tail_market import (
    BINANCE,
    CLOB,
    GAMMA,
    SCALE,
    PublicFeed,
    ladder,
    parse_book,
    public_json,
    closest_to_five_cents,
    strike_rows,
)

QUOTE_SECONDS = 3


def market_books(markets):
    tokens = {m["token"]: m for m in markets}
    req = Request(
        CLOB + "/books",
        data=json.dumps([{"token_id": token} for token in tokens]).encode(),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "EdgePulse-Tail-Paper/1",
        },
    )
    with urlopen(req, timeout=6) as response:
        data = json.load(response)
    if not isinstance(data, list):
        raise TypeError("批量盘口响应无效")
    stamp = time.time_ns() // 1_000_000
    books, seen = {}, set()
    for raw in data:
        token = str(raw["asset_id"])
        if token not in tokens or token in seen:
            raise ValueError("批量盘口包含不匹配或重复的代币")
        seen.add(token)
        try:
            book = parse_book(raw, tokens[token], stamp)
        except (ValueError, TypeError, KeyError):
            continue
        if book["bids"] and book["asks"]:
            books[token] = book
    if not books:
        raise ValueError("本期暂无可核验的新鲜双边盘口")
    return books


def quoted_strikes(markets, books, history, spot):
    quotes = {
        t: {
            "price": (b["bids"][0][0] + b["asks"][0][0]) / (2 * SCALE),
            "start": b["source_ms"] // 1000,
            "width": 0,
        }
        for t, b in books.items()
    }
    rows = strike_rows(markets, quotes, history, spot)
    for r in rows:
        b = books.get(r["token"])
        if b:
            r.update(bid=b["bids"][0][0] / SCALE, ask=b["asks"][0][0] / SCALE)
    return rows


def rank_books(markets, books, history, spot):
    return closest_to_five_cents(quoted_strikes(markets, books, history, spot))


def latest_spot():
    trade = public_json(BINANCE + "/aggTrades", {"symbol": "BTCUSDT", "limit": 1})[-1]
    price, traded = float(trade["p"]), int(trade["T"]) / 1000
    if not math.isfinite(price) or price <= 0 or not -2 <= time.time() - traded <= 30:
        raise ValueError("BTC 最近成交价已过期")
    return price, traded


class DailyQuotes:
    """One producer per daily worker, independent of HTTP viewers and the formal decision loop."""

    def __init__(self, period_for, use_daily_history=False):
        self.period_for = period_for
        self.history = PublicFeed() if use_daily_history else None
        self.catalog = None
        self.state = {
            "interval": QUOTE_SECONDS,
            "ok": False,
            "count": 0,
            "message": "正在读取第一轮行情",
        }

    def collect(self, p, pool):
        now = time.time()
        if not self.catalog or self.catalog[0] != p["event"] or now >= self.catalog[1]:
            event = public_json(GAMMA + "/events/slug/" + p["event"])
            markets = ladder(event, {**p, "cut": min(int(now), p["cut"])})
            if not markets:
                raise ValueError("官方尚无本期可交易的日度合约")
            self.catalog = p["event"], now + 300, markets
        markets = self.catalog[2]
        spot_future = pool.submit(latest_spot)
        try:
            books = market_books(markets)
        finally:
            spot, traded = spot_future.result()
        stamps = [b["source_ms"] / 1000 for b in books.values()]
        rows = []
        for m in markets:
            b = books.get(m["token"])
            rows.append(
                {
                    "strike": m["strike"],
                    "bid": b["bids"][0][0] / SCALE if b else None,
                    "ask": b["asks"][0][0] / SCALE if b else None,
                    "source_at": b["source_ms"] / 1000 if b else None,
                }
            )
        result = {
            **p,
            "spot": spot,
            "spot_at": traded,
            "rows": rows,
            "quoted": len(books),
            "total": len(markets),
            "latest_book_at": max(stamps),
        }
        # The original preview uses the same daily returns as previously. Its once-a-day
        # decision still uses the historical reference at the scheduled cutoff.
        if self.history:
            anchor = p["cut"] if now >= p["cut"] else p["cut"] - 86400
            if anchor > now:
                anchor -= 86400
            _, changes = self.history.daily_history(anchor)
            ranked, chosen, reason = rank_books(markets, books, changes, spot)
            result["preview"] = {
                **p,
                "formal": False,
                "spot": spot,
                "spot_at": traded,
                "history_end": anchor,
                "strikes": ranked,
                "chosen": chosen,
                "reason": reason,
            }
        return result

    def scan(self, pool):
        from .tail_paper import problem

        now = time.time()
        p = self.period_for(int(now))
        last = self.state
        count = last["count"]
        if last.get("event") != p["event"]:
            last = {**p}
        retry = QUOTE_SECONDS
        try:
            result = self.collect(p, pool)
            at = time.time()
            if result.get("preview"):
                result["preview"]["at"] = at
            self.state = {
                **result,
                "interval": QUOTE_SECONDS,
                "ok": True,
                "count": count + 1,
                "attempt_at": now,
                "at": at,
                "message": "",
            }
        except (
            OSError,
            HTTPException,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            InvalidOperation,
        ) as exc:
            if isinstance(exc, HTTPError) and exc.code in (418, 429, 503):
                value = (exc.headers or {}).get("Retry-After", "")
                retry = max(QUOTE_SECONDS, int(value) if value.isdigit() else 15)
            elif isinstance(exc, HTTPError) and exc.code == 404:
                retry = 30
            self.state = {
                **last,
                "interval": QUOTE_SECONDS,
                "ok": False,
                "count": count,
                "attempt_at": now,
                "message": problem(exc),
            }
        return retry

    def run(self, stop):
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="daily-spot") as pool:
            while not stop.is_set():
                started = time.monotonic()
                delay = self.scan(pool)
                # A slow request already consumed its interval. Explicit upstream
                # backoff starts when the response arrives.
                if self.state["ok"]:
                    delay = max(0, started + QUOTE_SECONDS - time.monotonic())
                stop.wait(delay)
