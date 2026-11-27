"""Estimate the BTC five-minute closing direction from past BTC/USD TWAP moves."""
from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from pathlib import Path

TWAP = "price.crypto.twap"
SOURCE = "https://data.chain.link/streams/btc-usd-twap-60s-streams"
MIN_SAMPLES = 60
MIN_EDGE = 0.03
MAX_AGE_MS = 4000


def lower_probability(wins, samples):
    """One-sided 95% Wilson lower bound for the observed frequency."""
    z = 1.644853626951
    p = wins / samples
    adjustment = z * z / samples
    radius = z * math.sqrt((p * (1 - p) + adjustment / 4) / samples)
    return max(0.0, (p + adjustment / 2 - radius) / (1 + adjustment))


def read_only(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)


def estimate(directory: Path, market, now_ms):
    """Apply previous non-overlapping rounds' remaining returns to the current TWAP."""
    if market.get("resolution_source") != SOURCE:
        return {"reason": "等待核实本场 BTC/USD TWAP 结算规则"}
    start = market["start"]
    with closing(read_only(directory / "polybot2other-real-btc.sqlite3")) as markets:
        identity = markets.execute(
            """SELECT condition_id, up_token, down_token, started_at, ends_at, target_price
               FROM market_rounds WHERE round_id=? AND symbol='BTC'""", (market["slug"],)
        ).fetchone()
    expected = (market["condition"], market["up"], market["down"], start, market["end"])
    if not identity or identity[:5] != expected:
        return {"reason": "等待本场开盘基准和合约标识"}
    target = identity[5]
    with closing(read_only(directory / "live-accounts/market.references.sqlite3")) as db:
        db.execute("BEGIN")
        opening = db.execute(
            "SELECT price FROM reference_ticks WHERE channel=? AND source_ms=? AND received_ms<=?",
            (TWAP, start * 1000, now_ms),
        ).fetchone()
        if (not opening or not isinstance(target, (int, float)) or not math.isfinite(target)
                or target <= 0 or not math.isfinite(opening[0]) or abs(opening[0] - target) > .01):
            return {"reason": "等待开盘 TWAP 和本场目标价核对"}
        tick = db.execute(
            """SELECT source_ms,price FROM reference_ticks
               WHERE channel=? AND source_ms BETWEEN ? AND ? AND received_ms<=?
               ORDER BY source_ms DESC LIMIT 1""", (TWAP, now_ms - MAX_AGE_MS, now_ms, now_ms)
        ).fetchone()
        if not tick or tick[0] < start * 1000 or not math.isfinite(tick[1]) or tick[1] <= 0:
            return {"target_price": target, "reason": "当前 BTC TWAP 超过 4 秒或缺失"}
        stamp, price = tick
        result = dict(reference_ms=stamp, reference_price=price, target_price=target,
                      seconds_left=market["end"] - stamp // 1000)
        # Each validated past round contributes one return from the same elapsed
        # time through close. Ticks and validations must predate this decision.
        rows = db.execute(
            """WITH past AS (
                   SELECT CAST(substr(round_id,-10) AS INTEGER)*1000 AS opening
                   FROM reference_validation WHERE verified=1 AND checked_at<=? AND round_id BETWEEN ? AND ?)
               SELECT a.price,b.price FROM past
               JOIN reference_ticks a ON a.channel=? AND a.source_ms=past.opening+?
               JOIN reference_ticks b ON b.channel=? AND b.source_ms=past.opening+300000
               WHERE a.received_ms<=? AND b.received_ms<=? AND a.price>0 AND b.price>0""",
            (now_ms / 1000, f"btc-updown-5m-{start-48*3600}", f"btc-updown-5m-{start-300}",
             TWAP, stamp - start * 1000, TWAP, now_ms, now_ms),
        ).fetchall()
    returns = [b / a for a, b in rows if math.isfinite(a) and math.isfinite(b)]
    n = len(returns)
    result["samples"] = n
    if n < MIN_SAMPLES:
        return {**result, "reason": f"过去 48 小时同剩余期限只有 {n} 个可用场次，需要 {MIN_SAMPLES} 个"}
    return {**result, "up_wins": sum(price * change >= target for change in returns)}
