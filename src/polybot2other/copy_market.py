"""Public data used by the Tsamam Paper follower. Quantities are millionths."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import quote
from urllib.request import Request, urlopen

from .tail_market import GAMMA, SCALE, TAPE, PublicFeed, array, public_json, timestamp, units

WALLET = "0x1e461ad274aba0ad9f20730572386acc331624e3"
PUSD = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
# Polygon PositionManager 的 getPayout(uint256,uint256) 对已决份额返回六位精度的 pUSD。
POSITION_MANAGER = "0x006F54F7f9A22e0000CC2AB60031000000ae9fEF"
GET_PAYOUT_SELECTOR = "0x4c619e4c"
RPCS = ("https://polygon-bor-rpc.publicnode.com", "https://polygon.drpc.org")
STRATEGY = "TSAMAM_COPY_PAPER_V1"


def address(value):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", value) or int(value[2:], 16) == 0:
        raise ValueError("无效的 Polymarket 钱包地址")
    return value.lower()


def now_ms():
    return time.time_ns() // 1_000_000


def risk_group(title, outcome, event, condition):
    text, side = title.lower(), outcome.lower()
    for name, pattern in (
        ("BTC", r"\b(bitcoin|btc)\b"),
        ("ETH", r"\b(ethereum|eth)\b"),
    ):
        if not re.search(pattern, text):
            continue
        down = bool(re.search(r"\b(dip|below|under|fall|drop|down|lower)\b", text))
        up = bool(re.search(r"\b(above|over|reach|rise|up|higher)\b", text))
        if side in ("up", "down"):
            return f"{name}·{'看跌' if side == 'down' else '看涨'}"
        if side in ("yes", "no") and down != up:
            return f"{name}·{'看跌' if down == (side == 'yes') else '看涨'}"
        return name + "·方向未分类"
    return "事件·" + (event or condition)


def pages(endpoint, params, *, wallet=WALLET, history_only=False):
    args = {"limit": 250, **params, "user": wallet}
    rows, cursors = [], set()
    for _ in range(100):
        page = public_json(f"{TAPE}/{endpoint}", args)
        batch = page["data"]
        if not isinstance(batch, list) or any(
            str(r["proxy_wallet"]).lower() != wallet for r in batch
        ):
            raise ValueError("公开数据的钱包或分页不匹配")
        rows.extend(batch)
        pagination = page["pagination"]
        if not pagination["has_more"] or history_only:
            return rows
        cursor = pagination.get("next_cursor")
        if not cursor or cursor in cursors:
            raise ValueError("公开记录分页不完整")
        cursors.add(cursor)
        args["cursor"] = cursor
    raise ValueError("公开记录过多，等待完整同步")


def signals(rows):
    """Newest-first API order. Distinguish different and even identical fills inside one tx."""
    result, repeats = [], Counter()
    for row in reversed(rows):
        if row.get("type", "TRADE") != "TRADE" or row["side"] not in ("BUY", "SELL"):
            raise ValueError("公开成交类型异常")
        token, cond = str(row["token_id"]), row["condition_id"].lower()
        tx = row["transaction_hash"].lower()
        if not token.isdecimal() or not all(
            re.fullmatch(r"0x[\da-f]{64}", v) for v in (cond, tx)
        ):
            raise ValueError("公开成交缺少交易或合约标识")
        px, size = units(row["price"]), units(row["size"])
        at = int(row["timestamp"])
        if not 0 < px <= SCALE or size <= 0 or at <= 0:
            raise ValueError("公开成交价格或数量无效")
        # Both public endpoints share these fields; the activity endpoint also reports cash.
        identity = (tx, cond, token, row["side"], at, size, px)
        repeats[identity] += 1
        key = hashlib.sha256(repr((*identity, repeats[identity])).encode()).hexdigest()
        cost = (
            units(row["usdc_size"])
            if "usdc_size" in row
            else (px * size + SCALE // 2) // SCALE
        )
        result.append(
            {
                "key": key,
                "token": token,
                "cond": cond,
                "tx": tx,
                "side": row["side"],
                "at": at,
                "size": size,
                "price": px,
                "notional": cost,
                "title": row["title"],
                "slug": row["slug"],
                "outcome": row["outcome"],
                "grp": risk_group(
                    row["title"], row["outcome"], row.get("event_slug"), cond
                ),
            }
        )
    return sorted(result, key=lambda row: row["at"])


def rpc(url, method, params):
    data = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    ).encode()
    req = Request(
        url,
        data,
        {"Content-Type": "application/json", "User-Agent": "EdgePulse-Copy/1"},
    )
    with urlopen(req, timeout=5) as response:
        return json.load(response)["result"]


def public_cash(wallet=WALLET):
    for url in RPCS:
        try:
            if int(rpc(url, "eth_chainId", []), 16) != 137:
                continue
            block = rpc(url, "eth_getBlockByNumber", ["latest", False])
            if not -5 <= time.time() - int(block["timestamp"], 16) <= 120:
                continue
            arg = {"to": PUSD, "data": "0x70a08231" + wallet[2:].zfill(64)}
            value = rpc(url, "eth_call", [arg, block["number"]])
            if re.fullmatch(r"0x[\da-fA-F]{64}", value):
                return int(value, 16)
        except (OSError, ValueError, TypeError, KeyError):
            continue
    raise ValueError("公开链上现金余额暂未核实")


def fee_for(shares, price, fee):
    rate, exponent = fee
    p = Decimal(price) / SCALE
    # Cash units are micro-dollars. The exchange rounds fees to five USD decimals.
    return 10 * int(
        (shares * rate * (p * (1 - p)) ** exponent / 10).quantize(
            Decimal(1), rounding=ROUND_HALF_UP
        )
    )


def copy_outcome_tokens(row):
    """按官方结果顺序取份额 ID。V2 只取 positionIds，避免串用旧协议标识。"""
    version = row.get("version")
    if version is None and not row.get("positionIds"):
        version = "v1"  # 兼容只返回 clobTokenIds 的旧市场响应。
    field = {"v1": "clobTokenIds", "v2": "positionIds"}.get(version)
    if field is None:
        raise ValueError("官方市场协议无法确认")
    tokens = []
    for value in array(row.get(field)):
        if (type(value) not in (str, int) or not re.fullmatch(r"[1-9][0-9]{0,77}", str(value))
                or int(value) >= 2**256):
            raise ValueError("官方份额标识无效")
        tokens.append(str(value))
    if not tokens or len(set(tokens)) != len(tokens):
        raise ValueError("官方份额标识缺失或重复")
    return tokens


def v2_payout(token):
    data = GET_PAYOUT_SELECTOR + f"{int(token):064x}{SCALE:064x}"
    for url in RPCS:
        try:
            if int(rpc(url, "eth_chainId", []), 16) != 137:
                continue
            # 已最终确认的区块才可入账。RPC 错误或合约回退均不能记为零兑付。
            value = rpc(url, "eth_call", [{"to": POSITION_MANAGER, "data": data}, "finalized"])
            if re.fullmatch(r"0x[0-9a-fA-F]{64}", value) and int(value, 16) <= SCALE:
                return int(value, 16)
        except (OSError, ValueError, TypeError, KeyError):
            continue
    raise ValueError("V2 官方链上兑付尚待核实")


class CopyFeed(PublicFeed):
    def __init__(self, wallet=WALLET):
        super().__init__()
        self.wallet = wallet

    def activity(self, start=None):
        return signals(
            pages(
                "activity",
                {"type": "TRADE", **({"start": start} if start else {})},
                wallet=self.wallet, history_only=start is None,
            )
        )

    def portfolio(self):
        started = int(time.time())
        with ThreadPoolExecutor(3) as pool:
            pos = pool.submit(pages, "positions", {"status": "OPEN"}, wallet=self.wallet)
            value = pool.submit(public_json, TAPE + "/value", {"user": self.wallet})
            cash = pool.submit(public_cash, self.wallet)
            rows, marked, collateral = (
                pos.result(),
                value.result()["data"],
                cash.result(),
            )
        if marked["proxy_wallet"].lower() != self.wallet:
            raise ValueError("公开估值的钱包不匹配")
        positions = [
            {
                "token": str(r["token_id"]),
                "title": r["title"],
                "outcome": r["outcome"],
                "qty": units(r["current_size"]),
                "value": units(r["current_value"]),
                "at": int(r["last_event_at"] or 0),
                "status": r["status"],
            }
            for r in rows
            if units(r["current_size"])
        ]
        if len({r["token"] for r in positions}) != len(positions):
            raise ValueError("公开持仓分页重复")
        return {
            "started": started,
            "at": int(time.time()),
            "cash": collateral,
            "marked": units(marked["value"]),
            "positions": positions,
        }

    def index_status(self):
        data = public_json(TAPE + "/status")["data"]
        return {
            "computed": data["computed_at"],
            "lag": next(
                r["age_seconds"]
                for r in data["serving"]["mechanisms"]
                if r["name"] == "activity_feed"
            ),
        }

    def verify_recent(self):
        return signals(
            pages("trades", {"taker_only": "false", "limit": 100}, wallet=self.wallet, history_only=True)
        )

    def _position_market(self, m):
        row = public_json(GAMMA + "/markets/slug/" + quote(m["slug"], safe=""))
        tokens = copy_outcome_tokens(row)
        outcomes = array(row["outcomes"])
        if (
            row["conditionId"].lower() != m["cond"]
            or row.get("slug", m["slug"]) != m["slug"]
            or len(tokens) != len(outcomes)
            or len(set(outcomes)) != len(outcomes)
            or m["token"] not in tokens
            or outcomes[tokens.index(m["token"])] != m["outcome"]
        ):
            raise ValueError("官方结算方向与持仓不匹配")
        if row.get("version") == "v2":
            # V2 条件标识最低一字节为零，份额标识的同一字节表示结果序号。
            cond = m["cond"]
            if (not re.fullmatch(r"0x[0-9a-f]{62}00", cond)
                    or len(tokens) != 2
                    or any(int(token) != int(cond, 16) + i for i, token in enumerate(tokens))):
                raise ValueError("V2 份额与官方结算条件不匹配")
        return row, tokens

    def manual_sell_inputs(self, m):
        with ThreadPoolExecutor(max_workers=2) as pool:
            market = pool.submit(self._position_market, m)
            fee = pool.submit(self.fee, {"token": m["token"], "condition_id": m["cond"]})
            book = self.book({"token": m["token"], "condition": m["cond"]})
            row, _ = market.result()
            fees = fee.result()
        if (row.get("slug") != m["slug"] or row.get("active") is not True
                or row.get("closed") is not False or row.get("acceptingOrders") is not True
                or row.get("enableOrderBook") is not True or row.get("umaResolutionStatus") == "resolved"):
            raise ValueError("该市场已停止接受订单或持仓信息已变化")
        if row.get("endDate"):
            book["market_end_ms"] = timestamp(row["endDate"]) * 1000
            if book["market_end_ms"] <= now_ms():
                raise ValueError("市场已到期，请等待模拟结算")
        book["verified_market"] = (m["token"], m["cond"], m["slug"], m["outcome"])
        return book, fees

    def payout(self, m):
        row, tokens = self._position_market(m)
        if row.get("closed") is not True:
            return None
        if row.get("version") == "v2":
            return v2_payout(m["token"])
        if row.get("umaResolutionStatus") != "resolved":
            return None
        payouts = [Decimal(str(v)) for v in array(row["outcomePrices"])]
        if len(tokens) != 2 or sorted(payouts) not in (
            [0, 1],
            [Decimal(".5"), Decimal(".5")],
        ):
            raise ValueError("官方结算金额待核对")
        return units(payouts[tokens.index(m["token"])])
