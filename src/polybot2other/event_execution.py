"""Shared public-book execution math for the independent event Paper accounts."""

from decimal import Decimal

from .copy_ledger import LOT, affordable
from .copy_market import fee_for
from .tail_market import SCALE, cost, units

BOOK_MAX_MS = 30_000
RECEIPT_MAX_MS = 3_000


def checked_book(raw, now, *, mark_only=False):
    if not raw:
        raise ValueError("尚无可核对盘口")
    source, received, requested = (raw[k] for k in ("source_ms", "received_ms", "requested_ms"))
    if (
        not all(type(x) is int for x in (source, received, requested))
        or not now - BOOK_MAX_MS <= source <= received <= now
        or not now - RECEIPT_MAX_MS <= received <= now
        or not 0 < requested <= received
    ):
        raise ValueError("盘口时间过旧或无法核对")
    minimum, tick = units(raw["min_size"]), units(raw["tick"])
    rate, exponent = Decimal(str(raw["fee_rate"])), Decimal(str(raw["fee_exponent"]))
    if (
        minimum <= 0
        or not 0 < tick < SCALE
        or not rate.is_finite()
        or not 0 <= rate <= 1
        or not exponent.is_finite()
        or exponent != int(exponent)
        or not 0 <= exponent <= 4
    ):
        raise ValueError("市场费率、价格档位或最小份额无效")
    book = {"source": source, "minimum": minimum, "fee": (rate, int(exponent))}
    for side in ("bids", "asks"):
        levels = [(units(p), units(q)) for p, q in raw[side]]
        if any(not 0 < p < SCALE or p % tick or q <= 0 for p, q in levels) or len(
            {p for p, _ in levels}
        ) != len(levels):
            raise ValueError("盘口档位或深度无效")
        book[side] = sorted(levels, reverse=side == "bids")
    if not mark_only and (not book["asks"] or not book["bids"]):
        raise ValueError("缺少双边可交易报价")
    if book["asks"] and book["bids"] and book["bids"][0][0] >= book["asks"][0][0]:
        raise ValueError("盘口买卖报价交叉")
    return book


def take_asks(book, budget, *, limit=SCALE, max_qty=None):
    shares = gross = fees = 0
    for px, shown in book["asks"]:
        if px > limit or (max_qty is not None and shares >= max_qty):
            break
        if max_qty is not None:
            shown = min(shown, max_qty - shares)
        qty = min(shown, affordable(budget, px, book["fee"])) // LOT * LOT
        if not qty:
            continue
        amount, fee = cost(px, qty), fee_for(qty, px, book["fee"])
        if amount + fee >= qty:
            break
        shares += qty
        gross += amount
        fees += fee
        budget -= amount + fee
    return shares, gross, fees


def mark_value(book, quantity):
    remaining, net = quantity, 0
    for px, depth in book["bids"]:
        qty = min(remaining, depth)
        net += qty * px // SCALE - fee_for(qty, px, book["fee"])
        remaining -= qty
        if remaining == 0:
            return net
    return None
