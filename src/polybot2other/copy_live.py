"""Tsamam wallet view and local source-feed reader."""

from decimal import Decimal, InvalidOperation
from http.client import HTTPConnection, HTTPException
import json
import time
from urllib.parse import urlencode

import httpx

from .copy_ledger import FOLLOW_SECS, PORTFOLIO_TTL, proportional_buy
from .copy_live_ledger import live_buy_capacity, live_capital_limits
from .copy_market import SCALE, STRATEGY, WALLET
from .tail_market import parse_book


def read_leader(path="/api/live-input", *, wallet=WALLET):
    conn = HTTPConnection("127.0.0.1", 8798, timeout=2.5)
    try:
        params = {"scope": "account"} if path == "/api/status" else {}
        if wallet != WALLET:
            params["leader"] = wallet
        if params:
            path += "?" + urlencode(params)
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status == 200:
            payload = json.load(response)
            if isinstance(payload, dict):
                return payload
    except (OSError, HTTPException, ValueError):
        pass
    finally:
        conn.close()
    return {}


def register_paper_account(wallet, name):
    conn = HTTPConnection("127.0.0.1", 8798, timeout=8)
    try:
        conn.request("POST", "/api/accounts", json.dumps({"leader": wallet, "name": name}),
                     {"Content-Type": "application/json", "X-Paper-Action": "follow-account"})
        response = conn.getresponse()
        if response.status != 200 or json.load(response).get("leader") != wallet:
            raise ValueError("account mismatch")
    except (OSError, HTTPException, ValueError) as exc:
        raise RuntimeError("暂时无法建立模拟账本，请稍后重试添加") from exc
    finally:
        conn.close()


def mark_positions(exchange, positions):
    """Value the live shares at the best bid for display; manual execution obtains its own quote."""
    by_token = {}
    for p in positions:
        p.update(mark_price=None, mark_at=None, floating_pnl=None)
        by_token.setdefault(p["token"], []).append(p)
    if not by_token:
        return
    try:
        response = exchange.http.post(exchange.settings.clob_url.rstrip("/") + "/books",
                                      json=[{"token_id": token} for token in by_token], timeout=2)
        response.raise_for_status()
        books = response.json()
    except (httpx.HTTPError, ValueError):
        return
    if not isinstance(books, list):
        return
    received_ms = time.time_ns() // 1_000_000
    for raw in books:
        if not isinstance(raw, dict):
            continue
        holdings = by_token.get(str(raw.get("asset_id")))
        if not holdings:
            continue
        token = str(raw["asset_id"])
        try:
            book = parse_book(raw, {"token": token, "condition": str(raw["market"]).lower()}, received_ms)
            if not (0 <= received_ms - book["source_ms"] <= 30_000 and book["bids"]):
                continue
            bid = book["bids"][0][0]
        except (KeyError, ValueError, TypeError, ArithmeticError):
            continue
        for p in holdings:
            if p.get("cond") and p["cond"].lower() == str(raw["market"]).lower():
                p.update(mark_price=bid, mark_at=book["source_ms"] / 1000,
                         floating_pnl=p["qty"] * bid // SCALE - p["basis"])


def live_units(value):
    try:
        amount = Decimal(str(value)) * SCALE
    except InvalidOperation as exc:
        raise ValueError("金额精度无效") from exc
    if not amount.is_finite() or amount < 0 or amount != amount.to_integral_value():
        raise ValueError("金额精度无效")
    return int(amount)


def wallet_budget(runner, now):
    """试算和真实下单都读取同一钱包现金、挂单及本地预留快照。"""
    result = {"wallet_ready": False, "reason": ""}
    with runner._lock:
        wallet = dict(runner.wallet)
        orders_at = runner.open_orders_at
        if (not wallet.get("ready") or wallet.get("stale")
                or not 0 <= now - wallet.get("checked_at", 0) <= 25):
            result["reason"] = "等待交易所确认真实钱包余额"
            return result
        try:
            cash = live_units(wallet.get("balance"))
        except ValueError:
            result["reason"] = "等待核实真实钱包现金金额"
            return result
        result.update(wallet_ready=True, address=wallet.get("address_masked"), cash=cash,
                      checked_at=wallet["checked_at"], currency=wallet.get("currency"))
        if not 0 <= now - orders_at <= 25:
            result["reason"] = "等待核实钱包挂单占用"
            return result
    try:
        free = min(cash, live_units(runner.available_cash()))
    except ValueError:
        result["reason"] = "等待核实钱包可用现金"
        return result
    with runner._lock:
        if runner.wallet != wallet or runner.open_orders_at != orders_at:
            result["reason"] = "钱包余额或挂单刚刚更新，正在重新试算"
            return result
    limits = live_capital_limits(cash)
    result.update(limits=limits, budget_basis=limits["budget_basis"], wallet_free=free, reserved=cash-free)
    return result


def snapshot(runner, leader, now, *, execution=None, source_wallet=WALLET, source_name="Tsamam"):
    result = {"mode": "LIVE_PREVIEW", "orders_enabled": False, "as_of": now, "latest_buy": None,
              **wallet_budget(runner, now)}
    if result["reason"]:
        return result
    limits = result["limits"]
    exposure = (execution or {}).get("exposure") or {}
    capacity = live_buy_capacity(limits, result["wallet_free"], exposure)
    with runner._lock:
        geo = dict(runner.geo)
    result.update(available=capacity,
                  geo_blocked=geo.get("blocked") if geo.get("ready") and
                  0 <= now-geo.get("checked_at", 0) <= 300 else None)
    source = (leader or {}).get("source") or {}
    if (not leader or leader.get("strategy") != STRATEGY or leader.get("wallet") != source_wallet
            or leader.get("mode") != "PAPER_ONLY" or not 0 <= now-source.get("at", 0) <= PORTFOLIO_TTL
            or any(type(source.get(k)) is not int or source[k] < 0 for k in ("cash", "marked"))):
        result["reason"] = f"等待 {source_name} 的最新资产估值"
        return result
    total = source["cash"] + source["marked"]
    if total <= 0:
        result["reason"] = f"{source_name} 总资产为零，无法确定跟随比例"
        return result
    # The example models a new market and direction. The last signal has identifiable exposure.
    single_cap = min(capacity, limits["market_cap"], limits["group_cap"])
    result.update(leader_equity=total, leader_checked_at=source["at"], single_cap=single_cap,
                  per_hundred=min(single_cap, proportional_buy(100*SCALE, limits["deploy"], total)))
    latest = max((r for r in leader.get("recent", []) if r.get("side") == "BUY"
                  and type(r.get("notional")) is int and r["notional"] > 0 and 0 < r["at"] <= now),
                 key=lambda r: (r["at"], r["seen_ms"], r["key"]), default=None)
    if latest:
        target = proportional_buy(latest["notional"], limits["deploy"], total)
        market_used = exposure.get("markets", {}).get(latest.get("cond"), 0)
        group_used = exposure.get("groups", {}).get(latest.get("grp"), 0)
        target = min(target, max(0, limits["market_cap"]-market_used), max(0, limits["group_cap"]-group_used))
        result["latest_buy"] = {"at": latest["at"], "title": latest["title"], "outcome": latest["outcome"],
                                "leader_notional": latest["notional"], "target": min(target, single_cap),
                                "within_window": now - latest["at"] <= FOLLOW_SECS}
    return result
