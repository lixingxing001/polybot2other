"""Read-only market inputs and final-minute TWAP fair values for BTC five-minute Paper."""

from __future__ import annotations

import math
import sqlite3
from bisect import bisect_right
from contextlib import closing
from pathlib import Path
from statistics import stdev

from .split_direction import MAX_AGE_MS, SOURCE, TWAP, read_only
from .split_feed import SplitFeed, fee_rate, metadata, official_result
from .tail_market import CLOB, GAMMA, public_json

SPOT = "price.crypto"
MINUTE = 60_000
SIGMA_CHANGES = 30


def check_rule(raw):
    description = " ".join(str(raw.get("description") or "").lower().split())
    if (raw.get("resolutionSource") != SOURCE or "time-weighted average price (twap)" not in description
            or "greater than or equal to the price at the beginning" not in description
            or 'otherwise, it will resolve to "down"' not in description):
        raise ValueError("BTC 五分钟市场的 TWAP 来源或涨跌结算规则未通过核验")


def forecast(target_price, end_s, now_ms, ticks):
    """Forecast from ordered spot (source_ms, dollars, received_ms[, snapshot]) rows.

    The 31 UTC minute-boundary marks form 30 completed one-minute price changes.
    Both clocks must be visible by decision time. Historical snapshots may supply
    known prices, but only a live spot update can establish current freshness.
    """
    result = {"target_price": target_price}
    if not isinstance(target_price, (int, float)) or not math.isfinite(target_price) or target_price <= 0:
        return {"reason": "缺少可核对的开盘 TWAP"}
    if not end_s * 1000 - 300_000 <= now_ms < end_s * 1000:
        return {**result, "reason": "尚未开盘或已到截止时间"}
    stamps, prices = [], []
    latest_received = latest_snapshot = None
    for row in ticks:
        stamp, price, received = row[:3]
        if not isinstance(stamp, int) or not isinstance(received, (int, float)) or not math.isfinite(received):
            return {**result, "reason": "Chainlink 瞬时行情的来源或接收时间无效"}
        if stamp > now_ms or received > now_ms:
            continue
        if (not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0
                or (stamps and stamp <= stamps[-1])):
            return {**result, "reason": "Chainlink 瞬时行情的价格或时间顺序无效"}
        stamps.append(stamp)
        prices.append(price)
        latest_received = received
        latest_snapshot = len(row) > 3 and bool(row[3])
    if not stamps:
        return {**result, "reason": "缺少决策时已收到的 Chainlink 瞬时价"}
    as_of, spot = stamps[-1], prices[-1]
    tau = (end_s * 1000 - as_of) / MINUTE
    result.update(spot=spot, as_of_ms=as_of, received_ms=latest_received,
                  age_ms=now_ms - as_of, tau_minutes=tau)
    if (latest_snapshot or now_ms - as_of > MAX_AGE_MS or now_ms - latest_received > MAX_AGE_MS
            or tau > 5):
        return {**result, "reason": "等待本场新鲜的 Chainlink 瞬时价"}

    last_minute = as_of // MINUTE * MINUTE
    marks = []
    for minute in range(SIGMA_CHANGES, -1, -1):
        boundary = last_minute - minute * MINUTE
        index = bisect_right(stamps, boundary) - 1
        if index < 0 or boundary - stamps[index] > MAX_AGE_MS:
            return {**result, "reason": "最近 30 个完整一分钟价差的边界行情不足",
                    "sigma_changes": max(0, len(marks) - 1)}
        marks.append(prices[index])
    sigma = stdev(b - a for a, b in zip(marks, marks[1:]))
    result.update(sigma_dollar_min=sigma, sigma_changes=SIGMA_CHANGES,
                  sigma_end_ms=last_minute, sigma_start_ms=last_minute-SIGMA_CHANGES*MINUTE)
    if sigma <= 0 or not math.isfinite(sigma):
        return {**result, "reason": "最近 30 个一分钟价差不足以估算波动率"}

    if tau >= 1:
        known_seconds, average, mean = 0.0, None, spot
        deviation = sigma * math.sqrt(tau - 2 / 3)
    else:
        begin = (end_s - 60) * 1000
        index = bisect_right(stamps, begin) - 1
        if index < 0 or begin - stamps[index] > MAX_AGE_MS:
            return {**result, "reason": "最终 60 秒窗口的起点缺少 Chainlink 瞬时价"}
        integral, cursor = 0.0, begin
        for i in range(index + 1, len(stamps)):
            if stamps[i] - stamps[i - 1] > MAX_AGE_MS:
                return {**result, "reason": "最终 60 秒窗口的 Chainlink 瞬时行情不连续"}
            integral += prices[i - 1] * (stamps[i] - cursor)
            cursor = stamps[i]
        known_seconds = (as_of - begin) / 1000
        average = integral / (as_of - begin)
        mean = (1 - tau) * average + tau * spot
        deviation = sigma * math.sqrt(tau**3 / 3)

    z = (mean - target_price) / deviation
    p_up = .5 * math.erfc(-z / math.sqrt(2))
    return {**result, "known_seconds": known_seconds, "observed_average": average,
            "projected_final_twap": mean, "remaining_sigma_dollars": deviation,
            "p_up": p_up, "p_down": 1.0 - p_up}


class TwapFeed(SplitFeed):
    def __init__(self, reference_dir=Path("/market-source")):
        self.reference_dir = Path(reference_dir)

    def market(self, start):
        if start % 300:
            raise ValueError("起始时间未对齐 BTC 五分钟市场")
        raw = public_json(f"{GAMMA}/markets/slug/btc-updown-5m-{start}")
        market = metadata(raw, start)
        check_rule(raw)
        if raw.get("closed") is not False or raw.get("acceptingOrders") is not True:
            raise ValueError("BTC 五分钟市场尚未接单或已经关闭")
        market["resolution_source"] = SOURCE
        return market, fee_rate(public_json(f"{CLOB}/clob-markets/{market['condition']}"), market)

    def model(self, market, now_ms):
        if market.get("resolution_source") != SOURCE:
            return {"reason": "等待核对本场 Chainlink BTC/USD TWAP 来源"}
        start = market["start"]
        try:
            with closing(read_only(self.reference_dir / "polybot2other-real-btc.sqlite3")) as db:
                round_row = db.execute("""
                    SELECT condition_id,up_token,down_token,started_at,ends_at,target_price
                    FROM market_rounds WHERE round_id=? AND symbol='BTC'""", (market["slug"],)).fetchone()
            identity = (market["condition"], market["up"], market["down"], start, start + 300)
            if (not round_row or round_row[:5] != identity or market["end"] != start + 300
                    or not isinstance(round_row[5], (int, float)) or not math.isfinite(round_row[5])):
                return {"reason": "本场开盘基准或合约代币身份尚未核实"}
            with closing(read_only(self.reference_dir / "live-accounts/market.references.sqlite3")) as db:
                db.execute("BEGIN")
                opening = db.execute("""
                    SELECT price FROM reference_ticks WHERE channel=? AND source_ms=? AND received_ms<=?
                    """, (TWAP, start*1000, now_ms)).fetchone()
                if (not opening or not isinstance(opening[0], (int, float)) or not math.isfinite(opening[0])
                        or opening[0] <= 0 or abs(round_row[5] - opening[0]) > .01):
                    return {"reason": "本场开盘基准与开盘时刻的 60 秒 TWAP 暂未对上"}
                ticks = db.execute("""
                    SELECT source_ms,price,received_ms,snapshot FROM reference_ticks
                    WHERE channel=? AND source_ms BETWEEN ? AND ? AND received_ms<=?
                    ORDER BY source_ms""", (SPOT, now_ms - (SIGMA_CHANGES+1)*MINUTE - 2*MAX_AGE_MS,
                                            now_ms, now_ms)).fetchall()
            return forecast(opening[0], market["end"], now_ms, ticks)
        except sqlite3.Error as exc:
            return {"reason": f"暂未取得只读 BTC 行情数据（{type(exc).__name__}）"}

    def resolve(self, market):
        raw = public_json(f"{GAMMA}/markets/slug/{market['slug']}")
        check_rule(raw)
        return official_result(raw, market)
