"""Read-only Polymarket sources for JamesBonder007's independent Paper comparison."""

from __future__ import annotations

import hashlib
import json
import re
import time
from decimal import Decimal
from urllib.parse import quote
from urllib.request import Request, urlopen

from .tail_market import CLOB, GAMMA, SCALE, TAPE, array, parse_book, public_json, timestamp

WALLET = "0x4d1466c694b26a71e426bd3295ebbb07727b2366"
NAME = "JamesBonder007"
PROFILE = "https://polymarket.com/@" + NAME
HASH = re.compile(r"0x[0-9a-f]{64}")
BANDS = (("80_97", "80–<97¢"), ("97_100", "97–<100¢"), ("other", "其他均价"))


def clock_ms():
    return time.time_ns() // 1_000_000


def number(raw):
    value = Decimal(str(raw))
    if not value.is_finite():
        raise ValueError("官方数据包含无效金额")
    return value


def trade_record(row):
    cond, tx = str(row["condition_id"]).lower(), str(row["transaction_hash"]).lower()
    px, qty = number(row["price"]), number(row["size"])
    token, side, at = str(row["token_id"]), row["side"], int(row["timestamp"])
    slug, outcome = row["slug"], row["outcome"]
    if (str(row["proxy_wallet"]).lower() != WALLET or side not in ("BUY", "SELL")
            or not HASH.fullmatch(cond) or not HASH.fullmatch(tx) or not token.isdecimal()
            or not slug or not outcome or not 0 < px <= 1 or qty <= 0 or at <= 0):
        raise ValueError("官方钱包成交身份或量价不符")
    # Identical rows within one transaction lack a public log index. Conservatively
    # coalesce those executions instead of multiplying a trade on page overlaps.
    identity = (tx, cond, token, side, at, str(px.normalize()), str(qty.normalize()))
    key = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return dict(key=key, slug=slug, event_slug=row.get("event_slug"), title=row["title"],
                outcome=outcome, condition=cond, side=side, token=token, at=at, tx=tx,
                price=float(px), size=float(qty))


def binary_market(raw, slug, condition, watched_tokens):
    tokens = list(map(str, array(raw["clobTokenIds"])))
    outcomes = array(raw["outcomes"])
    events = raw.get("events") or []
    if (not HASH.fullmatch(condition) or raw["slug"] != slug or raw["conditionId"].lower() != condition
            or len(tokens) != 2 or len(set(tokens)) != 2 or not all(t.isdecimal() for t in tokens)
            or len(outcomes) != 2 or len(set(outcomes)) != 2 or not all(isinstance(o, str) and o for o in outcomes)
            or not set(watched_tokens) <= set(tokens) or len(events) != 1 or not events[0].get("slug")):
        raise ValueError("二元合约、方向或父事件未获官方确认")
    return dict(slug=slug, condition=condition, title=raw["question"], event=events[0]["slug"],
                end=timestamp(raw["endDate"]), tokens=tokens, outcomes=outcomes)


def fees(raw, market, gamma):
    expected = dict(zip(market["tokens"], market["outcomes"], strict=True))
    if (str(raw["c"]).lower() != market["condition"] or raw.get("ao") is not True
            or {str(r["t"]): r["o"] for r in raw["t"]} != expected):
        raise ValueError("CLOB 订单状态或结果代币不匹配")
    schedule = raw.get("fd")
    if schedule is None and gamma.get("feesEnabled") is False:
        return 0., 1
    if not isinstance(schedule, dict):
        raise ValueError("官方费率尚未确认")
    rate, exponent = number(schedule["r"]), number(schedule["e"])
    if (not 0 <= rate <= 1 or exponent not in (0, 1, 2, 3, 4)
            or (gamma.get("feesEnabled") is False and rate != 0)):
        raise ValueError("官方费率无效")
    return float(rate), int(exponent)


def final_payouts(raw, market):
    verified = binary_market(raw, market["slug"], market["condition"], market["tokens"])
    if dict(zip(verified["tokens"], verified["outcomes"])) != dict(zip(market["tokens"], market["outcomes"])):
        raise ValueError("官方兑付方向与持仓不匹配")
    if raw.get("closed") is not True or raw.get("umaResolutionStatus") != "resolved":
        return None
    values = [number(p) for p in array(raw["outcomePrices"])]
    if sorted(values) not in ([0, 1], [Decimal(".5"), Decimal(".5")]):
        raise ValueError("官方兑付比例待核对")
    return dict(zip(verified["tokens"], map(float, values), strict=True))


def closed_summary(rows):
    def empty():
        return dict(total=0, wins=0, losses=0, flat=0, profits=Decimal(0),
                    loss_amount=Decimal(0), net=Decimal(0))
    totals, bands, seen = empty(), {k: empty() for k, _ in BANDS}, set()
    for r in rows:
        key = str(r["token_id"])
        if (r["proxy_wallet"].lower() != WALLET or r["status"] != "CLOSED" or key in seen):
            raise ValueError("参考账户已平仓位分页不完整或重复")
        seen.add(key)
        pnl, avg = number(r["realized_pnl"]), number(r["avg_price"])
        band = "80_97" if Decimal(".80") <= avg < Decimal(".97") else (
            "97_100" if Decimal(".97") <= avg < 1 else "other")
        for g in (totals, bands[band]):
            g["total"] += 1
            g["net"] += pnl
            if pnl > 0:
                g["wins"] += 1
                g["profits"] += pnl
            elif pnl < 0:
                g["losses"] += 1
                g["loss_amount"] += pnl
            else:
                g["flat"] += 1
    def display(group):
        return {k: float(v) if isinstance(v, Decimal) else v for k, v in group.items()}
    return {**display(totals), "bands": [dict(id=k, label=label, **display(bands[k])) for k,label in BANDS],
            "checked_ms": clock_ms()}


class JamesFeed:
    def profile(self):
        d = public_json(GAMMA + "/public-profile", {"address": WALLET})
        if d["proxyWallet"].lower() != WALLET or str(d["name"]).casefold() != NAME.casefold():
            raise ValueError("官方账户名称与参考钱包不符")
        return True

    def trades(self, since):
        params = {"user": WALLET, "limit": 100, "taker_only": "false"}
        rows, cursors, previous = {}, set(), float("inf")
        for _ in range(30):
            d = public_json(TAPE + "/trades", params)
            for r in d["data"]:
                v = trade_record(r)
                if v["at"] > previous:
                    raise ValueError("官方成交流顺序不连续")
                previous = v["at"]
                rows[v["key"]] = v
            if previous < since or d["pagination"]["has_more"] is False:
                # Include the initial page for a clearly labelled recent-history reference.
                return list(rows.values())
            cursor = d["pagination"]["next_cursor"]
            if not cursor or cursor in cursors:
                break
            cursors.add(cursor)
            params["cursor"] = cursor
        raise ValueError("参考钱包成交分页不完整")

    def stats(self):
        d = public_json(TAPE + "/user-stats", {"user": WALLET})["data"]
        if d["proxy_wallet"].lower() != WALLET:
            raise ValueError("统计数据的钱包不匹配")
        p = d["all_time_pnl"]
        fields = {"realized": "realized_market_pnl", "unrealized": "unrealized_pnl",
                  "position_pnl": "position_pnl", "income": "wallet_income",
                  "economic_pnl": "economic_pnl", "volume_usdc": "volume_usdc"}
        return dict(source_at=int(p["timestamp"]), markets=int(d["trades"]), fills=int(p["trade_count"]),
                    checked_ms=clock_ms(), **{key: float(number(p[src])) for key,src in fields.items()})

    def closed(self):
        params = {"user": WALLET, "status": "CLOSED", "limit": 500}
        rows, seen = [], set()
        for _ in range(200):
            d = public_json(TAPE + "/positions", params)
            rows.extend(d["data"])
            if d["pagination"]["has_more"] is False:
                return closed_summary(rows)
            cursor = d["pagination"]["next_cursor"]
            if not cursor or cursor in seen:
                break
            seen.add(cursor)
            params["cursor"] = cursor
        raise ValueError("官方已平仓位分页不完整")

    def metadata(self, job):
        raw = public_json(GAMMA + "/markets/slug/" + quote(job["slug"], safe=""))
        market = binary_market(raw, job["slug"], job["condition"], job["tokens"])
        if raw.get("closed") is not False or raw.get("acceptingOrders") is not True:
            return market, None
        rate = fees(public_json(f"{CLOB}/clob-markets/{market['condition']}"), market, raw)
        return market, rate

    def books(self, market, tokens, rate):
        if not set(tokens) <= set(market["tokens"]):
            raise ValueError("请求盘口的代币不属于当前市场")
        payload = json.dumps([{"token_id": t} for t in tokens]).encode()
        req = Request(CLOB + "/books", data=payload, headers={"Content-Type": "application/json",
                      "User-Agent": "EdgePulse-James-Paper/1"})
        requested = clock_ms()
        with urlopen(req, timeout=5) as response:
            rows = json.load(response)
        received, result = clock_ms(), {}
        for row in rows:
            token = str(row["asset_id"])
            if token not in tokens or token in result:
                raise ValueError("CLOB 返回了错误或重复的代币")
            b = parse_book(row, {"token": token, "condition": market["condition"]}, received)
            levels = {key: [(px/SCALE, qty/SCALE) for px,qty in b[key]] for key in ("bids", "asks")}
            result[token] = {**levels, "source_ms": b["source_ms"], "received_ms": received,
                             "requested_ms": requested, "fee_rate": rate[0], "fee_exponent": rate[1],
                             "min_size": b["minimum"]/SCALE, "tick": b["tick"]/SCALE}
        if set(result) != set(tokens):
            raise ValueError("CLOB 未返回全部请求的盘口")
        return result

    def resolve(self, market):
        raw = public_json(GAMMA + "/markets/slug/" + quote(market["slug"], safe=""))
        payouts = final_payouts(raw, market)
        if payouts is not None or raw.get("closed") is not True or raw.get("umaResolutionStatus"):
            return payouts
        # Some older markets omit Gamma's UMA status. Accept a separate official
        # CLOB final winner only if both contracts, results and values agree.
        info = public_json(f"{CLOB}/markets/{market['condition']}")
        if info.get("closed") is not True or info.get("condition_id", "").lower() != market["condition"]:
            return None
        expected = dict(zip(market["tokens"], market["outcomes"], strict=True))
        tokens = info.get("tokens") or []
        if (len(tokens) != 2 or {str(t["token_id"]): t["outcome"] for t in tokens} != expected
                or sum(t.get("winner") is True for t in tokens) != 1
                or any(type(t.get("winner")) is not bool or number(t["price"]) != int(t["winner"])
                       for t in tokens)):
            return None
        return {str(t["token_id"]): float(t["winner"]) for t in tokens}
