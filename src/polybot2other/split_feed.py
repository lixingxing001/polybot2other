"""Public BTC five-minute market, order book, trade and settlement observations."""

from __future__ import annotations

import hashlib
import json
import re
import time
from decimal import Decimal
from urllib.request import Request, urlopen

from .tail_market import CLOB, GAMMA, SCALE, TAPE, array, parse_book, public_json, timestamp

WALLET = "0x56f609c609975454bf851f0d91079fbc4a5fe251"
HASH = re.compile(r"0x[0-9a-f]{64}")
ADDRESS = re.compile(r"0x[0-9a-f]{40}")


def clock_ms():
    return time.time_ns() // 1_000_000


def metadata(raw, start):
    slug = f"btc-updown-5m-{start}"
    condition = str(raw["conditionId"]).lower()
    outcomes = array(raw["outcomes"])
    tokens = list(map(str, array(raw["clobTokenIds"])))
    if (raw.get("slug") != slug or timestamp(raw["eventStartTime"]) != start
            or timestamp(raw["endDate"]) != start + 300 or not HASH.fullmatch(condition)
            or sorted(outcomes) != ["Down", "Up"] or len(tokens) != 2 or len(set(tokens)) != 2
            or not all(token.isdecimal() and int(token) > 0 for token in tokens)):
        raise ValueError("BTC 五分钟市场身份、起止时间或代币无效")
    return {"slug": slug, "condition": condition, "start": start, "end": start + 300,
            "up": tokens[outcomes.index("Up")], "down": tokens[outcomes.index("Down")]}


def official_result(raw, market):
    identity = metadata(raw, market["start"])
    if any(market[k] != v for k, v in identity.items()):
        raise ValueError("官方结算市场或代币与建仓记录不符")
    if raw.get("closed") is not True or raw.get("umaResolutionStatus") != "resolved":
        return None
    prices = list(map(lambda v: Decimal(str(v)), array(raw["outcomePrices"])))
    if prices == [Decimal("0.5"), Decimal("0.5")]:
        return "Void"
    if sorted(prices) != [0, 1]:
        raise ValueError("官方兑付比例待核对")
    return array(raw["outcomes"])[prices.index(1)]


def fee_rate(raw, market):
    sides = {str(v["t"]): v["o"] for v in raw["t"]}
    if (str(raw["c"]).lower() != market["condition"]
            or sides != {market["up"]: "Up", market["down"]: "Down"}
            or raw.get("ao") is not True):
        raise ValueError("CLOB 市场、方向或接单状态不匹配")
    fee = raw["fd"]
    rate, exponent = Decimal(str(fee["r"])), Decimal(str(fee["e"]))
    if not rate.is_finite() or not 0 <= rate <= 1 or exponent != 1 or fee.get("to") is not True:
        raise ValueError("CLOB 的费率、指数或 Maker 费规则未受支持")
    return float(rate)


def book_rows(rows, market, rate, received_ms):
    tokens = {market["up"], market["down"]}
    books = {}
    for row in rows:
        tok = str(row["asset_id"])
        if tok not in tokens or tok in books:
            raise ValueError("CLOB 盘口代币重复或与市场不符")
        parsed = parse_book(row, {"token": tok, "condition": market["condition"]}, received_ms)
        out = {key: [(p / SCALE, size / SCALE) for p, size in parsed[key]]
               for key in ("bids", "asks")}
        books[tok] = {**out, "tick": parsed["tick"] / SCALE, "min_size": parsed["minimum"] / SCALE,
                      "source_ms": parsed["source_ms"], "received_ms": received_ms, "fee_rate": rate}
    if set(books) != tokens:
        raise ValueError("CLOB 缺少一侧盘口")
    return books


def print_row(row, market, leader=False):
    token, wallet = str(row["token_id"]), str(row["proxy_wallet"]).lower()
    tx, side = str(row["transaction_hash"]).lower(), row["side"]
    if (row["condition_id"].lower() != market["condition"] or row["slug"] != market["slug"]
            or row["outcome"] not in ("Up", "Down") or token != market[row["outcome"].lower()]
            or side not in (("BUY", "SELL") if leader else ("BUY",)) or not HASH.fullmatch(tx)
            or not ADDRESS.fullmatch(wallet) or (leader and wallet != WALLET)):
        raise ValueError("公开成交的钱包、方向或市场不匹配")
    price, size = Decimal(str(row["price"])), Decimal(str(row["size"]))
    at = int(row["timestamp"])
    if not (price.is_finite() and size.is_finite() and 0 < price <= 1 and size > 0 and at > 0):
        raise ValueError("公开成交的量价无效")
    # The public API has no log index. Collapse indistinguishable fills inside a
    # transaction rather than risk using the same volume twice on pagination/restarts.
    identity = [tx, wallet, token, side, str(price.normalize()), str(size.normalize()), at]
    key = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return {"key": key, "token": token, "side": side, "at": at, "price": float(price),
            "size": float(size), "tx": tx}


class SplitFeed:
    def market(self, start):
        raw = public_json(f"{GAMMA}/markets/slug/btc-updown-5m-{start}")
        market = metadata(raw, start)
        if raw.get("closed") is not False or raw.get("acceptingOrders") is not True:
            raise ValueError("BTC 五分钟合约尚未接单或已经关闭")
        market["resolution_source"] = raw.get("resolutionSource")
        return market, fee_rate(public_json(f"{CLOB}/clob-markets/{market['condition']}"), market)

    def books(self, market, rate):
        payload = [{"token_id": market["up"]}, {"token_id": market["down"]}]
        req = Request(CLOB + "/books", data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json", "User-Agent": "EdgePulse-Split-Paper/1"})
        with urlopen(req, timeout=5) as response:
            raw = json.load(response)
        return book_rows(raw, market, rate, clock_ms())

    def trades(self, market, start, end, *, leader=False):
        # The signed change in the wallet's Up-minus-Down exposure needs both sides.
        params = {"condition": market["condition"], "start": start, "end": end, "limit": 500,
                  "taker_only": "false" if leader else "true"}
        if leader:
            params["user"] = WALLET
        else:
            params["side"] = "BUY"
        result, seen_cursors = {}, set()
        previous = float("inf")
        deadline = time.monotonic() + 6
        for _ in range(8):
            page = public_json(TAPE + "/trades", params)
            for raw in page["data"]:
                event = print_row(raw, market, leader)
                at = event["at"]
                if at > previous:
                    raise ValueError("公开成交未按时间倒序排列")
                previous = at
                if start <= at <= end:
                    result[event["key"]] = event
            # /trades can return older rows despite the requested time window.
            # Stop at the lower bound only after checking the page order.
            if previous < start or page["pagination"]["has_more"] is False:
                return sorted(result.values(), key=lambda v: (v["at"], v["key"]))
            cursor = page["pagination"]["next_cursor"]
            if not cursor or cursor in seen_cursors or time.monotonic() >= deadline:
                break
            seen_cursors.add(cursor)
            params["cursor"] = cursor
        raise ValueError("公开成交分页不完整，等待下一轮行情")

    def resolve(self, market):
        raw = public_json(f"{GAMMA}/markets/slug/{market['slug']}")
        return official_result(raw, market)
