"""Paper rules for simultaneous BTC 5m and 15m contracts on the same closing TWAP."""
from bisect import bisect_left
from dataclasses import dataclass, replace
from decimal import Decimal
import math
from statistics import NormalDist

from .copy_ledger import buy_cost
from .event_execution import take_asks
from .tail_market import SCALE, units


def covered_sides(long_open, short_open):
    """Return the leg for the 15m contract, then the 5m contract. Up wins a tie."""
    return ("Up", "Down") if long_open <= short_open else ("Down", "Up")


def middle_lower_bound(samples_by_day, lower, upper, projected, sigma):
    """Apply each day's empirical standardized forecast errors to the two current strikes."""
    if len(samples_by_day) != 2 or sigma <= 0 or not math.isfinite(sigma):
        return None
    lower_error = (lower - projected) / sigma
    upper_error = (upper - projected) / sigma
    z = NormalDist().inv_cdf(.95)
    bounds = []
    for errors in samples_by_day:
        sample_size = len(errors)
        if sample_size < 50:
            return None
        wins = bisect_left(errors, upper_error) - bisect_left(errors, lower_error)
        probability = wins / sample_size
        radius = z * math.sqrt(
            probability * (1 - probability) / sample_size + z * z / (4 * sample_size * sample_size)
        )
        bounds.append(max(0., (probability + z * z / (2 * sample_size) - radius) / (1 + z * z / sample_size)))
    return min(bounds)


@dataclass(frozen=True)
class Ask:
    token: str
    price: int            # microdollars per share
    shown: float          # shares at the best ask
    minimum: float        # exchange minimum shares
    rate: Decimal
    source_ms: float


@dataclass(frozen=True)
class PairOrder:
    quotes: tuple[Ask, Ask]
    shares: int           # whole shares on each contract
    reserves: tuple[int, int]  # microdollars, fees included


def order_at_asks(quotes, max_unit_cost, budget_micro, depth_fraction):
    """Size both FOKs at equal whole shares and reserve their worst-case combined outlay."""
    if not 0 < depth_fraction <= 1 or len(quotes) != 2 or quotes[0].token == quotes[1].token:
        return None
    if any(not 0 < leg.price < SCALE or leg.minimum <= 0 or leg.shown <= 0 for leg in quotes):
        return None
    raw_unit_cost = sum(
        leg.price / SCALE + float(leg.rate) * (leg.price / SCALE) * (1 - leg.price / SCALE)
        for leg in quotes
    )
    if raw_unit_cost > max_unit_cost + 1e-12:
        return None
    shares = min(
        math.floor(budget_micro / (SCALE * raw_unit_cost)),
        *(math.floor(leg.shown * depth_fraction) for leg in quotes),
    )
    while shares > 0:
        if any(shares < leg.minimum or shares * leg.price < SCALE for leg in quotes):
            return None
        reserves = tuple(buy_cost(shares * SCALE, leg.price, (leg.rate, 1)) for leg in quotes)
        if sum(reserves) <= min(budget_micro, max_unit_cost * shares * SCALE + 1e-5):
            return PairOrder(tuple(quotes), shares, reserves)
        shares -= 1
    return None


def widen_covered_limits(original, ticks, budget_micro, depth_fraction):
    """Spend half of the strictly covered spread on each venue's price limit."""
    def with_fee(price, rate):
        return price + rate * price * (1 - price / SCALE)

    current = [with_fee(leg.price, float(leg.rate)) for leg in original.quotes]
    headroom = (990_000 - sum(current)) / 2
    quotes = []
    for leg, tick, at_ask in zip(original.quotes, ticks, current):
        low, high = leg.price // tick, (SCALE - tick) // tick
        while low < high:
            middle = (low + high + 1) // 2
            if with_fee(tick * middle, float(leg.rate)) <= at_ask + headroom + 1e-7:
                low = middle
            else:
                high = middle - 1
        quotes.append(replace(leg, price=low * tick))
    result = order_at_asks(quotes, .99, budget_micro, depth_fraction)
    if result:
        assert result.shares <= original.shares and all(
            a.price >= b.price for a, b in zip(result.quotes, original.quotes))
    return result


def size_single_leg(quote, budget_micro, depth_fraction):
    """Size the 15m directional trade when a strict paired quote was observed."""
    unit_cost = quote.price + float(quote.rate) * quote.price * (1 - quote.price / SCALE)
    shares = min(math.floor(budget_micro / unit_cost), math.floor(quote.shown * depth_fraction))
    while shares >= quote.minimum and shares * quote.price >= SCALE:
        reserve = buy_cost(shares * SCALE, quote.price, (quote.rate, 1))
        if reserve <= budget_micro:
            return shares, reserve
        shares -= 1
    return None


def fill_leg(leg, shares, reserve, asks, fraction):
    """Match a share-denominated FOK against that token only. Return microdollars."""
    levels = [
        (units(price), math.floor(units(size) * fraction))
        for price, size in asks if price <= leg.price / SCALE + 1e-12
    ]
    book = {"asks": levels, "fee": (leg.rate, 1)}
    qty, notional, fees = take_asks(book, reserve, limit=leg.price, max_qty=shares * SCALE)
    if qty != shares * SCALE:
        return None
    assert notional + fees <= reserve
    return notional + fees, fees
