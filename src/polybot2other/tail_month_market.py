"""Public inputs for BTC monthly downside touch contracts."""

from __future__ import annotations

import calendar
import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from urllib.error import HTTPError

from .tail_market import (
    BINANCE,
    GAMMA,
    NY,
    SCALE,
    PublicFeed,
    market_tokens,
    public_json,
    timestamp,
)

HOUR = 3600
HISTORY_HOURS = 730 * 24
MIN_PRICE, MAX_PRICE = 10_000, 100_000  # per-share price in millionths of a dollar
EDGE = 30_000
MAX_SPREAD = 20_000
SCAN_INTERVAL = 900
MIN_WINDOWS = 20


def month_period(now):
    local = datetime.fromtimestamp(now, NY)
    start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=32)).replace(day=1)
    name = calendar.month_name[start.month].lower()
    return {
        "month": start.strftime("%Y-%m"),
        "day": local.date().isoformat(),
        "name": name,
        "event": f"what-price-will-bitcoin-hit-in-{name}-{start.year}",
        "start": int(start.timestamp()),
        "end": int(end.timestamp()),
    }


def monthly_ladder(event, period, now):
    if event.get("slug") != period["event"] or timestamp(event["endDate"]) != period["end"]:
        raise ValueError("官方月度事件或到期时间不匹配")
    rows, excluded, seen = [], 0, set()
    for m in event["markets"]:
        match = re.fullmatch(
            r"Will Bitcoin dip to \$([\d,]+) in " + period["name"] + r"\?", m["question"], re.IGNORECASE
        )
        if not match or m.get("closed") or m.get("acceptingOrders") is not True:
            continue
        rule = m.get("description", "").lower()
        if (
            not all(
                s in rule
                for s in (
                    "binance",
                    "btc/usdt",
                    "1 minute",
                    "low",
                    "equal to or lower",
                    "11:59",
                )
            )
            or not ("last day" in rule or "11:59 pm et on the last)" in rule)
            or timestamp(m["endDate"]) != period["end"]
        ):
            excluded += 1
            continue
        if "from the creation of this market" in rule and m.get("createdAt"):
            start = timestamp(m["createdAt"])
        elif "first day" in rule and "during the month" in rule:
            start = period["start"]
        else:
            excluded += 1
            continue
        if (
            start > now
            or now >= period["end"]
            or not m.get("acceptingOrdersTimestamp")
            or timestamp(m["acceptingOrdersTimestamp"]) > now
        ):
            continue
        strike = int(match[1].replace(",", ""))
        if strike in seen:
            raise ValueError("官方月度目标价重复")
        seen.add(strike)
        rows.append(
            {
                "strike": strike,
                "token": market_tokens(m)["Yes"],
                "condition": m["conditionId"].lower(),
                "slug": m["slug"],
                "start": start,
            }
        )
    return sorted(rows, key=lambda r: r["strike"]), excluded


def bars(interval, first, stop):
    """Read exactly the closed candles in [first, stop)."""
    step = HOUR if interval == "1h" else 60
    length = (stop - first) // step
    if not 0 < length <= 1000:
        raise ValueError("所需 K 线数量无效")
    data = public_json(
        BINANCE + "/klines",
        {
            "symbol": "BTCUSDT",
            "interval": interval,
            "startTime": first * 1000,
            "endTime": stop * 1000 - 1,
            "limit": length,
        },
    )
    if len(data) != length:
        raise ValueError("币安历史 K 线尚不完整")
    out = []
    for i, k in enumerate(data):
        at = first + i * step
        low, close = float(k[3]), float(k[4])
        if (
            k[0] != at * 1000
            or k[6] != (at + step) * 1000 - 1
            or not (0 < low <= close and math.isfinite(close))
        ):
            raise ValueError("币安 K 线价格或时间不连续")
        out.append((at, low, close))
    return out


def hourly_history(db, stop):
    start = stop - (HISTORY_HOURS + 1) * HOUR
    existing = {r[0] for r in db.execute("SELECT at FROM hourly WHERE at>=? AND at<?", (start, stop))}
    missing = []
    for t in range(start, stop, HOUR):
        if t in existing:
            continue
        if missing and missing[-1][1] == t and t - missing[-1][0] < 1000 * HOUR:
            missing[-1][1] += HOUR
        else:
            missing.append([t, t + HOUR])
    if missing:
        with ThreadPoolExecutor(max_workers=3) as pool:
            for part in pool.map(lambda span: bars("1h", *span), missing):
                with db:
                    db.executemany("INSERT OR IGNORE INTO hourly VALUES(?,?,?)", part)
        with db:
            db.execute("DELETE FROM hourly WHERE at<?", (start,))
    rows = db.execute(
        "SELECT at,low,close FROM hourly WHERE at>=? AND at<? ORDER BY at", (start, stop)
    ).fetchall()
    if len(rows) != HISTORY_HOURS + 1 or any(r[0] != start + i * HOUR for i, r in enumerate(rows)):
        raise ValueError("两年小时行情尚不完整")
    return rows


def touch_windows(history, hours):
    """Each return uses intraperiod lows, a preceding close, and nonoverlapping candles."""
    if hours < 1:
        return []
    end = len(history)
    minima = []
    while end - hours >= 1:
        start = end - hours
        minima.append(min(row[1] for row in history[start:end]) / history[start - 1][2])
        end = start
    return minima


class MonthlyFeed(PublicFeed):
    def __init__(self):
        super().__init__()
        self.boundary_hours = {}

    def elapsed_low(self, start, stop, history, recent):
        # A low in the minute spanning creation cannot be located more precisely.
        first = start // 60 * 60
        if first >= stop:
            return None
        values = []
        if first % HOUR and first // HOUR < stop // HOUR:
            hour = first // HOUR * HOUR
            if hour not in self.boundary_hours:
                self.boundary_hours[hour] = bars("1m", hour, hour + HOUR)
            values.extend(r[1] for r in self.boundary_hours[hour] if r[0] >= first)
        values.extend(r[1] for r in history if r[0] >= first)
        values.extend(r[1] for r in recent if first <= r[0] < stop)
        return min(values) if values else None

    def scan_month(self, db, period, now):
        try:
            event = public_json(GAMMA + "/events/slug/" + period["event"])
        except HTTPError as exc:
            if exc.code != 404:
                raise
            return {**period, "rows": [], "reason": "官方尚未挂牌本月合约"}
        markets, excluded = monthly_ladder(event, period, now)
        if not markets:
            return {
                **period,
                "rows": [],
                "excluded": excluded,
                "reason": "暂无可核验且接受挂单的月度下跌合约",
            }
        hour = now // HOUR * HOUR
        history = hourly_history(db, hour)
        minute = now // 60 * 60
        recent = bars("1m", hour, minute) if minute > hour else []
        spot = recent[-1][2] if recent else history[-1][2]
        hours = (period["end"] - minute) // HOUR
        minima = touch_windows(history, hours)
        rows = []
        self.boundary_hours = {
            t: v for t, v in self.boundary_hours.items() if t >= period["start"] - 35 * 86400
        }
        for market in markets:
            low = self.elapsed_low(market["start"], minute, history, recent)
            hits = sum(change <= market["strike"] / spot for change in minima)
            row = {
                **market,
                "low": low,
                "hits": hits,
                "samples": len(minima),
                "prob": hits / len(minima) if minima else None,
                "eligible": False,
                "reason": "",
            }
            if low is None:
                row["reason"] = "等待起算后的完整分钟行情"
            elif low <= market["strike"]:
                row["reason"] = "起算后已触及目标，等待官方处理"
            elif len(minima) < MIN_WINDOWS:
                row["reason"] = "剩余时长或历史样本不足"
            rows.append(row)

        def quote(r):
            try:
                screen_book(r, self.book(r))
            except (ValueError, OSError, KeyError) as exc:
                r["quote_error"] = True
                r["reason"] = str(exc)[:100] if isinstance(exc, ValueError) else "官方盘口暂不可核验"

        tradable = [r for r in rows if not r["reason"]]
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(quote, tradable))
        errors = sum(bool(r.get("quote_error")) for r in tradable)
        return {
            **period,
            "at": now,
            "spot": spot,
            "spot_at": minute,
            "hours": hours,
            "samples": len(minima),
            "excluded": excluded,
            "rows": rows,
            "quote_errors": errors,
            "reason": "本次可交易档位的盘口均暂不可核验" if tradable and errors == len(tradable) else "",
        }


def screen_book(row, book):
    row["eligible"] = False
    if not book["bids"] or not book["asks"]:
        row["reason"] = "缺少买盘或卖盘"
        return
    bid, ask = book["bids"][0][0], book["asks"][0][0]
    row.update(bid=bid / SCALE, ask=ask / SCALE, edge=row["prob"] - ask / SCALE)
    if not MIN_PRICE <= bid <= MAX_PRICE or bid % book["tick"]:
        row["reason"] = "挂买价超出 1～10 美分或价格单位不符"
    elif ask - bid > MAX_SPREAD:
        row["reason"] = "买卖差价超过 2 美分"
    elif row["hits"] * SCALE < row["samples"] * (ask + EDGE):
        row["reason"] = "历史触价频率高出卖价不足 3 个百分点"
    else:
        row.update(eligible=True, reason="达到入场条件")
