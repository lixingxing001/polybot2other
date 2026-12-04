"""Passive complete-set research rules. Times are microseconds, prices in mills."""

from dataclasses import dataclass
from math import floor

SECOND = 1_000_000


@dataclass(frozen=True)
class SplitQuoteRule:
    limit: int
    cancel_offset: int
    require_both_buys: bool


@dataclass(frozen=True)
class Trade:
    source: int
    receipt: int
    side: str
    price: int
    quantity: float


@dataclass(frozen=True)
class Top:
    source: int
    receipt: int
    bid: int
    ask: int


def can_post(top: Top | None, now: int, limit: int) -> bool:
    """Reject crossed, stale and marketable paired quotes."""
    return (top is not None and 0 <= now - top.source <= 3 * SECOND
            and 0 <= now - top.receipt <= 3 * SECOND
            and 0 < top.bid < top.ask < 1000
            and top.bid < limit and 1000 - top.ask < limit)


def saw_both_buys(tape: list[Trade], now: int, limit: int) -> bool:
    sides = {trade.side for trade in tape if now - 60*SECOND <= trade.source
             <= trade.receipt <= now and trade.price > limit and trade.quantity > 0}
    return sides == {'yes', 'no'}


def fill_quantities(tape: list[Trade], activated: int, canceled: int,
                    limit: int, minted: float) -> tuple[float, float]:
    """Apply strict same-token buyer trade-through even for the second sale.

    Source time determines whether the order was resting at the exchange.
    A print on the cancellation boundary is ambiguous and is excluded.
    The caller deduplicates prints and supplies only original buyer trades.
    """
    remaining = {'yes': minted, 'no': minted}
    for trade in tape:
        if (activated < trade.source < canceled and trade.price > limit
                and trade.side in remaining and trade.quantity > 0):
            executed = min(remaining[trade.side], floor(trade.quantity*100+1e-8)/100)
            remaining[trade.side] -= executed
    return tuple(round(minted-remaining[side], 2) for side in ('yes', 'no'))
