"""Public, read-only market inputs for the TAIL-R1 daily downside experiment."""

from __future__ import annotations

import calendar
import json
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from datetime import time as daytime
from decimal import Decimal
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
SCALE = 1_000_000
STAKE = 5 * SCALE
INITIAL = 1000 * SCALE
EXPOSURE_CAP = 30 * SCALE
DECISION_WINDOW = 300
ORDER_LIFE = 900
INDEX_GRACE = 300
BOOK_MAX_AGE_MS = 60_000
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
TAPE = "https://data-api.polymarket.com/v2"
BINANCE = "https://data-api.binance.vision/api/v3"


def units(value):
    n = Decimal(str(value))
    if not n.is_finite() or n < 0:
        raise ValueError("行情数值无效")
    return int(n * SCALE)


def cost(price, quantity):
    return (price * quantity + SCALE - 1) // SCALE


def entry_quantity(price):
    """Shares in micro-units after rounding the $5 maker order down to 0.01 share."""
    return (STAKE * SCALE // price) // 10_000 * 10_000


def timestamp(value):
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def period(day: date):
    end = int(datetime.combine(day, daytime(12), NY).timestamp())
    slug = f"bitcoin-above-on-{calendar.month_name[day.month].lower()}-{day.day}-{day.year}"
    return {"day": day.isoformat(), "event": slug, "end": end, "cut": end - 86_400}


def next_period(now):
    today = datetime.fromtimestamp(now, NY).date()
    return next(
        p for n in range(3) if (p := period(today + timedelta(days=n)))["cut"] + DECISION_WINDOW > now
    )


def public_json(url, params=None):
    if params:
        url += "?" + urlencode(params)
    req = Request(url, headers={"User-Agent": "EdgePulse-Tail-Paper/1", "Accept": "application/json"})
    with urlopen(req, timeout=6) as resp:
        return json.load(resp)


def array(raw):
    result = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(result, list):
        raise ValueError("官方列表格式无效")
    return result


def market_tokens(row):
    sides, tokens = array(row["outcomes"]), array(row["clobTokenIds"])
    if len(tokens) != 2 or set(sides) != {"Yes", "No"} or len(set(tokens)) != 2:
        raise ValueError("官方合约方向无效")
    return dict(zip(sides, map(str, tokens), strict=True))


def ladder(event, p):
    if event.get("slug") != p["event"] or timestamp(event["endDate"]) != p["end"]:
        raise ValueError("官方日度市场或结算时间不匹配")
    result = []
    for row in event["markets"]:
        rule = str(row.get("description", "")).lower()
        name = re.search(r"bitcoin be above \$([\d,]+) on", row["question"], re.IGNORECASE)
        start = row.get("acceptingOrdersTimestamp")
        if not name or not all(s in rule for s in ("binance", "btc/usdt", "1 minute", "12:00", "close")):
            continue
        if (
            row.get("closed")
            or row.get("acceptingOrders") is not True
            or not start
            or timestamp(start) > p["cut"]
        ):
            continue
        if timestamp(row["endDate"]) != p["end"]:
            continue
        result.append(
            {
                "token": market_tokens(row)["No"],
                "condition": row["conditionId"].lower(),
                "slug": row["slug"],
                "strike": int(name[1].replace(",", "")),
            }
        )
    if len({r["strike"] for r in result}) != len(result):
        raise ValueError("当期目标价重复")
    return result


def parse_book(raw, market, received_ms):
    if str(raw["asset_id"]) != market["token"] or str(raw["market"]).lower() != market["condition"]:
        raise ValueError("盘口与合约不匹配")
    source_ms = int(raw["timestamp"])
    if not -2_000 <= received_ms - source_ms <= BOOK_MAX_AGE_MS:
        raise ValueError("盘口已过期")

    def levels(side, reverse):
        by_price = {}
        for entry in raw[side]:
            px, qty = units(entry["price"]), units(entry["size"])
            if not 0 < px < SCALE or not qty or px in by_price:
                raise ValueError("盘口档位无效")
            by_price[px] = qty
        return sorted(by_price.items(), reverse=reverse)

    bids, asks = levels("bids", True), levels("asks", False)
    if bids and asks and bids[0][0] >= asks[0][0]:
        raise ValueError("盘口价格交叉")
    tick, minimum = units(raw["tick_size"]), units(raw["min_order_size"])
    if not tick or not minimum:
        raise ValueError("缺少最小交易数量或价格单位")
    return {
        "bids": bids,
        "asks": asks,
        "tick": tick,
        "minimum": minimum,
        "source_ms": source_ms,
        "received_ms": received_ms,
        "hash": str(raw.get("hash", "")),
    }


def close_history(candles, anchor):
    # Every observation belongs to a fully closed, adjacent 24h candle.
    rows = [r for r in candles if r[6] < anchor * 1000][-366:]
    if len(rows) != 366 or rows[-1][6] != anchor * 1000 - 1:
        raise ValueError("尚未取得观察时点前完整的 365 个日涨跌幅")
    for i, r in enumerate(rows):
        if r[6] - r[0] != 86_400_000 - 1 or (i and r[0] != rows[i - 1][6] + 1):
            raise ValueError("历史日线不连续")
    values = [float(r[4]) for r in rows]
    if not all(math.isfinite(n) and n > 0 for n in values):
        raise ValueError("日线收盘价无效")
    return values[-1], [b / a for a, b in zip(values, values[1:])]


def reference_price(token, at):
    query_at = int(at) - 1
    for _ in range(3):
        data = public_json(TAPE + "/prices-history", {"token_id": token, "as_of": query_at})
        points = data["data"]
        if not points:
            return None
        point = max(points, key=lambda item: int(item["timestamp"]))
        start, width = int(point["timestamp"]), int(point["resolution_seconds"])
        if width < 0 or start > query_at:
            raise ValueError("官方参考价时间无效")
        if width and start + width > at:
            query_at = start - 1
            continue
        if not 0 <= at - start <= 14400:
            return None
        price = Decimal(str(point["price"]))
        if not price.is_finite() or not 0 <= price <= 1:
            raise ValueError("官方历史参考价无效")
        return {"price": float(price), "start": start, "width": width}
    return None


def strike_rows(ladder_rows, prices, history, spot):
    ranked = []
    for m in ladder_rows:
        quote = prices.get(m["token"])
        hits = sum(change <= m["strike"] / spot for change in history)
        row = {
            **m,
            "mid": quote["price"] if quote else None,
            "sample": quote,
            "hits": hits,
            "probability": hits / len(history),
        }
        ranked.append(row)
    ranked.sort(key=lambda r: r["strike"])
    if not any(r["sample"] for r in ranked):
        raise ValueError("暂无有效公开价格")
    return ranked


def closest_to_five_cents(ranked):
    candidates = [r for r in ranked if r["mid"] is not None and 0.03 <= r["mid"] <= 0.07]
    if not candidates:
        return ranked, None, "有参考价的目标中，没有 3～7 美分的合约"
    chosen = min(candidates, key=lambda r: (abs(Decimal(str(r["mid"])) - Decimal(".05")), r["strike"]))
    if chosen["probability"] < chosen["mid"] + 0.03:
        return ranked, chosen, "历史下跌频率领先参考价不足 3 个百分点"
    return ranked, chosen, ""


def select_candidate(ladder_rows, prices, history, spot):
    return closest_to_five_cents(strike_rows(ladder_rows, prices, history, spot))


class PublicFeed:
    def __init__(self):
        self.history_cache = {}

    def daily_history(self, anchor):
        if anchor not in self.history_cache:
            hour = datetime.fromtimestamp(anchor, UTC).hour
            candles = public_json(
                BINANCE + "/klines",
                {
                    "symbol": "BTCUSDT",
                    "interval": "1d",
                    "timeZone": str(24 - hour),
                    "endTime": anchor * 1000 - 1,
                    "limit": 366,
                },
            )
            history = close_history(candles, anchor)
            self.history_cache = {anchor: history}
        return self.history_cache[anchor]

    def scan(self, p, now):
        try:
            event = public_json(GAMMA + "/events/slug/" + p["event"])
        except HTTPError as exc:
            if exc.code != 404:
                raise
            event = None
        if event is None:
            raise ValueError("官方尚未列出本期日度合约")
        rows = ladder(event, p)
        if not rows:
            raise ValueError("尚无符合结算规则的日度合约")
        formal = now >= p["cut"]
        anchor = p["cut"] if formal else p["cut"] - 86_400
        if anchor > now:
            anchor -= 86_400
        spot, returns = self.daily_history(anchor)
        spot_at = anchor
        if not formal:
            bars = public_json(BINANCE + "/klines", {"symbol": "BTCUSDT", "interval": "1m", "limit": 3})
            closed = [b for b in bars if b[6] < now * 1000]
            if not closed or not 0 <= now - closed[-1][6] / 1000 < 150:
                raise ValueError("盘前 BTC 参考价已过期")
            spot, spot_at = float(closed[-1][4]), (closed[-1][6] + 1) // 1000
            if not math.isfinite(spot) or spot <= 0:
                raise ValueError("盘前参考价无效")
        at = p["cut"] if formal else now
        with ThreadPoolExecutor(max_workers=4) as pool:
            quotes = list(pool.map(lambda r: reference_price(r["token"], at), rows))
        prices = {r["token"]: q for r, q in zip(rows, quotes, strict=True)}
        strikes, chosen, reason = select_candidate(rows, prices, returns, spot)
        if chosen and not formal:
            try:
                b = self.book(chosen)
                chosen.update(
                    bid=b["bids"][0][0] / SCALE if b["bids"] else None,
                    ask=b["asks"][0][0] / SCALE if b["asks"] else None,
                )
            except (ValueError, OSError, KeyError):
                pass
        return {
            **p,
            "formal": formal,
            "at": time.time(),
            "spot": spot,
            "spot_at": spot_at,
            "history_end": anchor,
            "strikes": strikes,
            "chosen": chosen,
            "reason": reason,
        }

    def book(self, m, *, live_info=None):
        raw = public_json(CLOB + "/book", {"token_id": m["token"]})
        if live_info is not None and (raw.get("version") not in (None, "", "ctf", "v1")
                                      or raw.get("neg_risk") is not live_info["neg_risk"]):
            raise ValueError("盘口交易协议或撮合合约与签名配置不符")
        return parse_book(raw, m, time.time_ns() // 1_000_000)

    def live_tokens(self, p, chosen):
        event = public_json(GAMMA + "/events/slug/" + p["event"])
        fields = ("slug", "strike", "condition", "token")
        if not any(all(row[k] == chosen[k] for k in fields) for row in ladder(event, p)):
            raise ValueError("本期日度合约、目标价或下跌代币已变化")
        row = next(row for row in event["markets"] if row["slug"] == chosen["slug"])
        return market_tokens(row)

    def trades(self, m):
        params = {"condition": m["condition_id"], "side": "SELL", "taker_only": "true", "limit": 200}
        result, cursors, previous = [], set(), float("inf")
        for _ in range(12):
            page = public_json(TAPE + "/trades", params)
            rows = page["data"]
            for row in rows:
                ts = int(row["timestamp"])
                if (
                    ts > previous
                    or row["condition_id"].lower() != m["condition_id"]
                    or row["side"] != "SELL"
                ):
                    raise ValueError("公开成交顺序或市场不匹配")
                previous = ts
                if ts * 1000 <= m["placed_ms"]:
                    return result
                if str(row["token_id"]) == m["token"]:
                    result.append(row)
            if page["pagination"]["has_more"] is False:
                return result
            cursor = page["pagination"]["next_cursor"]
            if not cursor or cursor in cursors:
                raise ValueError("公开成交分页不完整")
            cursors.add(cursor)
            params["cursor"] = cursor
        raise ValueError("公开成交尚未覆盖挂单时点")

    def fee(self, m):
        info = public_json(CLOB + "/clob-markets/" + m["condition_id"])
        if str(info["c"]).lower() != m["condition_id"] or m["token"] not in {
            str(r["t"]) for r in info["t"]
        }:
            raise ValueError("官方费率与合约不匹配")
        if "fd" not in info:
            raise ValueError("官方费率未知")
        rate, exponent = Decimal(str(info["fd"]["r"])), Decimal(str(info["fd"]["e"]))
        if not (0 <= rate <= 1 and exponent in (0, 1, 2, 3, 4)):
            raise ValueError("官方费率无效")
        return rate, int(exponent)

    def resolution(self, m, *, outcome="No"):
        row = public_json(GAMMA + "/markets/slug/" + m["slug"])
        return self.resolution_record(row, m, outcome)

    @staticmethod
    def resolution_record(row, m, outcome):
        if (
            row["slug"] != m["slug"]
            or row["conditionId"].lower() != m["condition_id"]
            or market_tokens(row)[outcome] != m["token"]
        ):
            raise ValueError("官方结算合约不匹配")
        if not row.get("closed") or row.get("umaResolutionStatus") != "resolved":
            return None
        payouts = [Decimal(str(v)) for v in array(row["outcomePrices"])]
        if sorted(payouts) not in ([0, 1], [Decimal(".5"), Decimal(".5")]):
            raise ValueError("官方结算金额待核对")
        return {
            "payout": units(payouts[array(row["outcomes"]).index(outcome)]),
            "condition": m["condition_id"],
            "token": m["token"],
            "source": "Gamma",
            "official_status": row["umaResolutionStatus"],
            "prices": [str(v) for v in payouts],
        }
