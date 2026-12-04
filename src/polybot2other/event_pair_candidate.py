"""Frozen price-pair candidate for offline replay and independent paper accounts."""

from typing import NamedTuple, Optional

SCALE = 1_000_000
SHARES = 5
MAX_BOOK_AGE_MS = 1_000
MAX_WAIT_MS = 10_000


class Book(NamedTuple):
    token: str
    received: int
    source: int
    bid: int  # Prices use 1/10,000 USD ticks.
    ask: int
    enough: bool  # Visible bid and at least five shares at the best ask.


class Pair(NamedTuple):
    high: Book
    low: Book
    reserved_micro: int


def buy_cost(price: int) -> int:
    """Five shares plus a conservative 0.10*p*(1-p) taker fee, in microdollars."""
    per_share_fee = (price * (10_000 - price) + 999) // 1000
    return SHARES * (price * 100 + per_share_fee)


def fresh(book: Book) -> bool:
    return (
        book.enough
        and 0 < book.bid < book.ask < 10_000
        and 0 <= book.received - book.source <= MAX_BOOK_AGE_MS
    )


def evaluate_pair(first: Book, second: Book, now: int) -> Optional[Pair]:
    """Call with the latest snapshots for the two tokens of one binary condition."""
    if first.token == second.token:
        return None
    for book in (first, second):
        if (
            not fresh(book)
            or not 0 <= now - book.received <= MAX_BOOK_AGE_MS
            or now - book.source > MAX_BOOK_AGE_MS
        ):
            return None
    high, low = sorted((first, second), key=lambda b: -b.ask)
    if not 8_000 <= high.ask < 9_700:
        return None
    cost = buy_cost(high.ask) + buy_cost(low.ask)
    if cost >= SHARES * SCALE:
        return None
    return Pair(high, low, cost)


def confirm_leg(
    book: Book,
    token: str,
    sent: int,
    source_at_signal: int,
    limit: int,
    latency_ms: int = 1_000,
    deterioration: int = 0,
) -> Optional[int]:
    """None awaits an eligible update, zero terminates without a fill, otherwise return price."""
    if book.received > sent + MAX_WAIT_MS:
        return 0
    if (
        book.token != token
        or book.received < sent + latency_ms
        or book.source <= source_at_signal
        or book.source <= sent
    ):
        return None
    price = book.ask + deterioration
    return price if fresh(book) and price <= limit else 0
