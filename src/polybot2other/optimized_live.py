"""BTC 主账户优化版的 V2 实盘盘口、含费签名和订单身份校验。"""
import time

from .copy_live_broker import BOOK_TTL, CopyLiveBroker
from .copy_live_protocol import exchange_domain
from .copy_ledger import LOT
from .managed_live_store import finite
from .tail_market import SCALE, units


def execution_book(exchange, market, token, indicative):
    if token not in (market.up_token, market.down_token) or market.up_token == market.down_token:
        raise ValueError("BTC 本期份额与交易方向不符")
    if not exchange.settings.live_trading_runtime_enabled or exchange.settings.live_trading_chain_id != 137:
        raise ValueError("BTC 实盘运行环境或链不匹配")
    _, client = exchange.client()
    outcome = "Up" if token == market.up_token else "Down"
    # 与跟单共用官方 Gamma/CLOB 的方向、Position ID、签名合约与费用核对。
    signal = {"cond": market.condition_id.lower(), "slug": market.slug or market.round_id,
              "token": token, "outcome": outcome}
    info, minimum = CopyLiveBroker(exchange)._market(signal, client)
    if (info["protocol"] != "v2" or indicative.get("taker_only") is not True
            or any(indicative[k] != info[k] for k in ("neg_risk", "fee_rate", "fee_exponent", "tick_size"))):
        exchange.market_info(market, force=True)
        raise ValueError("BTC 实盘市场规则发生变化，等待复核")
    info.update(condition_id=market.condition_id, up_token=market.up_token, down_token=market.down_token,
                min_order_size=minimum / SCALE)
    if minimum <= 0:
        raise ValueError("BTC 实盘缺少官方最低份额")
    # 仅共用严格校验的公开盘口读取器。真实签名与回执由实盘账本负责。
    book = exchange.paper_rest_book(token, market, {**info, "paper_protocol": "v2"})
    return info, book


def checked_context(info, market, token, outcome):
    """重启后也按签名前固化的市场、方向和签名域核对回执。"""
    if (info.get("protocol") != "v2" or type(info.get("neg_risk")) is not bool
            or (info.get("domain_version"), info.get("exchange")) != exchange_domain("v2", info["neg_risk"])
            or (info.get("condition_id"), info.get("up_token"), info.get("down_token")) !=
               (market.condition_id, market.up_token, market.down_token)
            or outcome not in ("Up", "Down") or token != (market.up_token if outcome == "Up" else market.down_token)):
        raise ValueError("BTC 实盘委托的协议、市场或份额不匹配")
    return info


def prepare(exchange, market, token, action, amount, limit, info, book, *, peer_shares=0, buy_limit=None):
    if (not exchange.settings.live_trading_runtime_enabled or exchange.settings.live_trading_chain_id != 137
            or exchange.legacy.readiness_errors()):
        raise ValueError("BTC 实盘签名环境不匹配")
    checked_context(info, market, token, "Up" if token == market.up_token else "Down")
    sdk, client = exchange.client()
    broker = CopyLiveBroker(exchange)
    price, minimum = units(limit), units(info["min_order_size"])
    if not 0 < price < SCALE or price % units(info["tick_size"]):
        raise ValueError("BTC 实盘限价不符合市场精度")
    valid_until = min(book["source_ms"] / 1000 + BOOK_TTL, book["received_ms"] / 1000 + 2.5, market.ends_at)
    buy = action == "BUY"
    if buy and not 0 < finite(amount) <= finite(buy_limit, .1, 10000):
        raise ValueError("BTC 优化版买单超过已保存的单笔含费预算")
    spendable = broker._spendable(sdk, client, token, buy, info)
    if buy:
        depth = sum(units(level["size"]) for level in book["asks"] if level["price"] <= limit)
        qty, cash, reserved, _ = broker._buy_quote(price, depth, minimum, units(amount), spendable, None, info)
        if not 0 < cash <= reserved <= units(amount):
            raise ValueError("BTC 优化版签名报价含费支出超出预算")
    elif action == "SELL":
        # FAK 最多出售本持仓可签名的整份精度，尾差留在原持仓等结算。
        qty = units(amount) // LOT * LOT
        if qty < minimum or qty > spendable - peer_shares - broker._reserved_sells(client, token):
            raise ValueError("本策略可卖份额、V2 授权或最低成交份额不足")
        cash = qty * price // SCALE
    else:
        raise ValueError("BTC 实盘订单方向无效")
    return broker._sign(sdk, client, info, action, token, price, qty, cash, valid_until)
