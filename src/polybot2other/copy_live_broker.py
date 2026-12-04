"""Price-bounded FAK execution of confirmed Tsamam signals on CTF markets."""
from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
from types import SimpleNamespace
from urllib.parse import quote

from py_clob_client_v2.clob_types import MarketOrderArgsV2, OpenOrderParams, OrderArgsV2, OrderType
from py_clob_client_v2.order_builder.builder import ROUNDING_CONFIG, get_contract_config

from .copy_ledger import FOLLOW_SECS, LOT
from .copy_market import SCALE, fee_for
from .james_feed import fees
from .managed_live_client import PreparedOrder, maximum_fee_ratio
from .tail_market import array, cost, parse_book, units


CENT = SCALE // 100
MIN_MARKET_BUY = SCALE  # CLOB marketable BUY floor of one whole pUSD before fees.
BOOK_TTL = 3
MANUAL_QUOTE_TTL = 20


class CopyWait(ValueError):
    def __init__(self, message, *, dust=False):
        super().__init__(message)
        self.dust = dust


class CopyUnsupported(ValueError):
    """A signal does not identify an executable market in this adapter."""


@dataclass
class CopyPreparedOrder(PreparedOrder):
    valid_until: float = 0


class CopyLiveBroker:
    def __init__(self, exchange):
        self.exchange = exchange

    def _get(self, url, **params):
        response = self.exchange.http.get(url, params=params)
        response.raise_for_status()
        return response.json()

    def _market(self, signal, client):
        condition, token, slug = signal["cond"], signal["token"], signal["slug"]
        gamma = self._get(self.exchange.settings.gamma_url.rstrip("/") + "/markets/slug/" + quote(slug, safe=""))
        if gamma.get("version") != "v1":
            # Protocol V2 uses positionIds, the ExchangeV3 signing domain and different receipts.
            raise CopyUnsupported("该市场协议未接入实盘跟单，目前支持 CTF v1 市场")
        tokens, outcomes = array(gamma["clobTokenIds"]), array(gamma["outcomes"])
        if (gamma.get("slug") != slug or str(gamma.get("conditionId")).lower() != condition
                or len(tokens) != len(outcomes) or len(set(tokens)) != len(tokens) or token not in tokens
                or outcomes[tokens.index(token)] != signal["outcome"]):
            raise CopyUnsupported("官方结果方向与对方成交不符")
        if (gamma.get("active") is not True or gamma.get("closed") is not False
                or gamma.get("acceptingOrders") is not True or gamma.get("enableOrderBook") is not True):
            raise CopyWait("市场目前未接受订单")
        meta = client.get_clob_market_info(condition)
        if meta.get("v") != "v1":
            raise CopyUnsupported("CLOB 未确认 CTF v1 市场协议")
        rate, exponent = fees(meta, {"tokens": tokens, "outcomes": outcomes, "condition": condition}, gamma)
        neg_risk = meta.get("nr", False)
        if type(neg_risk) is not bool or gamma.get("negRisk") is not neg_risk:
            raise CopyUnsupported("市场结算合约类型不一致")
        info = {"fee_rate": rate, "fee_exponent": exponent, "neg_risk": neg_risk,
                "tick_size": str(meta["mts"])}
        return info, units(meta["mos"])

    def _spendable(self, sdk, client, token, buy, info):
        contracts = get_contract_config(self.exchange.settings.live_trading_chain_id)
        spender = contracts.neg_risk_exchange_v2 if info["neg_risk"] else contracts.exchange_v2
        asset = sdk["AssetType"].COLLATERAL if buy else sdk["AssetType"].CONDITIONAL
        params = self.exchange.legacy._balance_allowance_params(sdk, asset, token_id=None if buy else token)
        raw = client.get_balance_allowance(params)
        allowances = {key.lower(): int(value) for key, value in (raw.get("allowances") or {}).items()}
        return min(int(raw["balance"]), allowances.get(spender.lower(), 0))

    @staticmethod
    def _buy_quote(price, depth, minimum, amount, spendable, first_cap, info):
        # An aggressive BUY has a collateral maker amount, encoded in whole cents.
        # Size the initial order at the smallest cent amount covering both minima.
        minimum_qty = ((minimum + LOT - 1) // LOT) * LOT
        minimum_cash = max(MIN_MARKET_BUY, ((cost(price, minimum_qty) + CENT - 1) // CENT) * CENT)

        fee_ratio = Decimal(0)
        if info["fee_rate"]:
            if info["fee_exponent"]:
                fee_ratio = Decimal(str(maximum_fee_ratio(info["fee_rate"], info["fee_exponent"],
                                                           float(info["tick_size"]), price / SCALE)))
            else:
                fee_ratio = Decimal(str(info["fee_rate"])) / Decimal(info["tick_size"])

        def with_fees(cash):
            # Taker fees round to 5 decimal places; round the reservation up.
            charge = (cash * fee_ratio / 10).to_integral_value(rounding=ROUND_CEILING)
            return cash + 10 * int(charge)

        smallest = with_fees(minimum_cash)
        uplift = amount < smallest
        if uplift and first_cap is None:
            raise CopyWait("小额累计，未达市场最低买入金额或份额", dust=True)
        ceiling = min(spendable, amount if first_cap is None else first_cap)
        if ceiling < smallest:
            raise CopyWait("最低买单含费支出超过资金或本场上限")
        if depth * price < minimum_cash * SCALE:
            raise CopyWait("可成交盘口深度不足最低买单")
        budget = smallest if uplift else min(amount, ceiling)
        # With 10-micro fee rounding, an exact budget boundary may need one cent less.
        cash = min(int(Decimal(budget) / (1 + fee_ratio)), depth * price // SCALE) // CENT * CENT
        if with_fees(cash) > budget:
            cash -= CENT
        if cash < minimum_cash:
            raise CopyWait("最低买单超过可用盘口或资金")
        precision = 10 ** (6 - ROUNDING_CONFIG[info["tick_size"]].amount)
        qty = (cash * SCALE // price) // precision * precision
        if qty < minimum or qty > depth:
            raise CopyWait("按交易所签名精度计算的买入份额不符合限制")
        return qty, cash, with_fees(cash), uplift

    @staticmethod
    def _reserved_sells(client, token):
        rows = client.get_open_orders(OpenOrderParams(asset_id=token), only_first_page=False)
        if not isinstance(rows, list):
            raise CopyWait("等待核对此合约的已有卖单")
        reserved = 0
        for row in rows:
            if (not isinstance(row, dict) or str(row.get("asset_id")) != token or
                    row.get("side") not in ("SELL", "BUY")):
                raise CopyWait("挂单与要卖出的合约不一致，请重新获取报价")
            if row["side"] == "SELL":
                original, matched = units(row["original_size"]), units(row["size_matched"])
                if matched > original:
                    raise CopyWait("等待核对挂卖份额")
                reserved += original - matched
        return reserved

    def _order_inputs(self, market, *, buy, deduct_sell_orders=False):
        token = market["token"]
        if (not self.exchange.settings.live_trading_runtime_enabled
                or self.exchange.settings.live_trading_chain_id != 137 or self.exchange.legacy.readiness_errors()):
            raise CopyWait("实盘签名未就绪")
        sdk, client = self.exchange.client()
        info, minimum = self._market(market, client)
        spendable = self._spendable(sdk, client, token, buy, info)
        if spendable <= 0:
            raise CopyWait("该合约可用余额或交易所授权不足")
        if deduct_sell_orders:
            spendable -= self._reserved_sells(client, token)
            if spendable <= 0:
                raise CopyWait("钱包可卖份额已被现有卖单占用")
        raw = self._get(self.exchange.settings.clob_url.rstrip("/") + "/book", token_id=token)
        if raw.get("version") not in (None, "v1", "ctf") or raw.get("neg_risk") is not info["neg_risk"]:
            raise CopyUnsupported("盘口协议与所选交易合约不符")
        book = parse_book(raw, {"token": token, "condition": market["cond"]}, int(time.time() * 1000))
        if book["minimum"] != minimum or book["tick"] != units(info["tick_size"]):
            raise CopyWait("盘口与市场的最小份额或价格单位发生变化")
        if not 0 <= book["received_ms"] - book["source_ms"] < BOOK_TTL * 1000:
            raise CopyWait("等待最新可成交盘口")
        levels = book["asks"] if buy else book["bids"]
        if not levels:
            raise CopyWait("缺少可成交报价")
        price, depth = levels[0]
        if price % book["tick"]:
            raise CopyWait("盘口价格不符合市场单位")
        return sdk, client, info, minimum, spendable, price, depth, book["source_ms"]

    def prepare(self, signal, amount_micro, *, first_buy_cap_micro=None):
        side, token, condition = signal["side"], signal["token"], signal["cond"]
        if side not in ("BUY", "SELL") or type(amount_micro) is not int or amount_micro <= 0:
            raise CopyUnsupported("跟单方向或分配金额无效")
        if first_buy_cap_micro is not None and (type(first_buy_cap_micro) is not int or first_buy_cap_micro < 0):
            raise ValueError("首笔买入上限无效")
        at, seen = signal["at"], signal["seen_ms"] / 1000
        cutoff = at + FOLLOW_SECS
        current = time.time()
        if not 0 < at <= current + 2 or not 0 < seen <= current + 2 or current >= cutoff:
            raise CopyWait("对方成交已超过跟单时限或时间不可核对")
        buy = side == "BUY"
        sdk, client, info, minimum, spendable, price, depth, source_ms = self._order_inputs(signal, buy=buy)
        valid_until = min(cutoff, source_ms / 1000 + BOOK_TTL)
        if source_ms < max(at * 1000, signal["seen_ms"]) or time.time() >= valid_until:
            raise CopyWait("等待跟单信号后的新盘口")
        fee = (Decimal(str(info["fee_rate"])), info["fee_exponent"])
        limit = price / SCALE
        uplift = False
        if buy:
            qty, gross, reserved, uplift = self._buy_quote(price, depth, minimum, amount_micro,
                                                          spendable, first_buy_cap_micro, info)
        else:
            if amount_micro // LOT * LOT < minimum:
                raise CopyWait("小额累计，分配不足市场最低份额", dust=True)
            qty = min(amount_micro, spendable, depth) // LOT * LOT
            if qty < minimum:
                raise CopyWait("可用持仓、合约授权或盘口深度不足最低份额")
            gross, reserved = price * qty // SCALE, qty
        charge = fee_for(qty, price, fee)
        net = gross + charge if buy else gross - charge
        leader = signal["price"]
        tolerance = min(5_000, leader // 20)
        if (not 0 < leader <= SCALE or net <= 0 or (buy and net * SCALE > qty * (leader + tolerance))
                or (not buy and net * SCALE < qty * (leader - tolerance))):
            raise CopyWait("含费成交价超出对方成交的跟单价差限制")
        prepared = self._sign(sdk, client, info, side, token, price, qty, gross, valid_until)
        context = {"condition": condition, "token": token, "action": side, "protocol": "v1", "limit": limit,
                   "amount_micro": reserved, "first_buy_uplift": uplift, "expires_at": valid_until, "info": info}
        return prepared, context

    def _sign(self, sdk, client, info, side, token, price, qty, gross, valid_until):
        if time.time() >= valid_until:
            raise CopyWait("签名前盘口已过期")
        buy = side == "BUY"
        options = sdk["PartialCreateOrderOptions"](tick_size=info["tick_size"], neg_risk=info["neg_risk"])
        if hasattr(options, "version"):
            options.version = 2
        if buy:
            args = MarketOrderArgsV2(token_id=token, price=Decimal(price) / SCALE,
                                     amount=Decimal(gross) / SCALE, side=sdk["Side"].BUY, order_type=OrderType.FAK)
            signed = client.create_market_order(args, options)
        else:
            args = OrderArgsV2(token_id=token, price=Decimal(price) / SCALE, size=Decimal(qty) / SCALE,
                               side=sdk["Side"].SELL)
            signed = client.create_order(args, options)
        cash, shares = ((int(signed.makerAmount), int(signed.takerAmount)) if buy
                        else (int(signed.takerAmount), int(signed.makerAmount)))
        if (not 0 < cash or str(signed.tokenId) != token or int(signed.side) != (0 if buy else 1)
                or int(signed.expiration) != 0 or shares != qty or cash != gross):
            raise CopyUnsupported("签名订单与跟单方向、份额或限价不一致")
        prepared = self.exchange._prepared(client, signed, info, side, token)
        if time.time() >= valid_until:
            raise CopyWait("签名时盘口已过期")
        return CopyPreparedOrder(prepared.external_id, signed, side, token, valid_until=valid_until)

    def _manual_quote(self, position, qty_limit=None):
        held, basis = position["qty"], position["basis"]
        if type(held) is not int or held <= 0 or type(basis) is not int or basis < 0:
            raise CopyWait("该跟单持仓没有可卖份额或成本尚未核实")
        sdk, client, info, minimum, spendable, price, depth, source_ms = self._order_inputs(
            position, buy=False, deduct_sell_orders=True
        )
        qty = min(held, spendable, depth, qty_limit if qty_limit is not None else held) // LOT * LOT
        if qty < minimum or qty <= 0:
            raise CopyWait("跟单持仓、可用份额或买一深度不足市场最低卖出份额")
        gross = price * qty // SCALE
        fee = fee_for(qty, price, (Decimal(str(info["fee_rate"])), info["fee_exponent"]))
        net = gross - fee
        if net <= 0:
            raise CopyWait("当前买价扣除手续费后无可收金额")
        allocated_cost = basis * qty // held
        now = time.time()
        quote = {"token": position["token"], "position_qty": held, "position_basis": basis, "qty": qty,
                 "basis": allocated_cost, "limit_price": price, "gross": gross, "fee": fee, "net": net,
                 "pnl": net - allocated_cost, "quoted_at": now, "expires_at": now + MANUAL_QUOTE_TTL}
        return quote, sdk, client, info, source_ms

    def preview_manual_sell(self, position):
        quote, *_ = self._manual_quote(position)
        return quote

    def prepare_manual_sell(self, position, quote):
        if not quote["quoted_at"] <= time.time() < quote["expires_at"]:
            raise CopyWait("手动卖出报价已过期，请重新获取报价")
        if ((position["token"], position["qty"], position["basis"])
                != (quote["token"], quote["position_qty"], quote["position_basis"])):
            raise CopyWait("跟单持仓已变化，请重新获取卖出报价")
        fresh, sdk, client, info, source_ms = self._manual_quote(position, qty_limit=quote["qty"])
        price, qty = fresh["limit_price"], fresh["qty"]
        if qty != quote["qty"] or price < quote["limit_price"] or fresh["net"] < quote["net"]:
            raise CopyWait("可卖份额、买价或扣费后可收金额已变化，请重新获取报价")
        valid_until = min(quote["expires_at"], source_ms / 1000 + BOOK_TTL)
        prepared = self._sign(sdk, client, info, "SELL", position["token"], price, qty, fresh["gross"], valid_until)
        context = {"condition": position["cond"], "token": position["token"], "action": "SELL", "protocol": "v1",
                   "limit": price / SCALE, "limit_price": price, "amount_micro": qty, "gross": fresh["gross"],
                   "fee": fresh["fee"], "net": fresh["net"], "expires_at": valid_until, "info": info}
        return prepared, context

    def submit(self, prepared):
        if not isinstance(prepared, CopyPreparedOrder) or prepared.post_only:
            raise ValueError("实盘跟单委托格式无效")
        if time.time() >= prepared.valid_until:
            return {"accepted": False, "rejected": True, "status": "EXPIRED", "external_id": None,
                    "error_code": "STALE_BOOK", "rejected_reason": "提交前盘口已过期", "trade_ids": []}
        return self.exchange.submit(prepared)

    def reconcile(self, order, context):
        if (context["protocol"] != "v1" or context["token"] != order["token_id"]
                or context["action"] != order["action"]):
            raise ValueError("跟单订单的市场、协议或方向不匹配")
        # The managed BTC expiry heuristic has no equivalent across copied markets.
        # Only reconcile by the signed hash, official order and Polygon fills.
        read_order = {**order, "strategy_id": "TSAMAM_COPY_LIVE", "state": "PENDING",
                      "limit_price": context["limit"]}
        market = SimpleNamespace(condition_id=context["condition"])
        return self.exchange.reconcile(read_order, market, context["info"])
