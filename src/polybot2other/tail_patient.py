"""Offline TAIL-R1 patient limit-order and trade-through replay rules."""

from dataclasses import dataclass
from decimal import Decimal, ROUND_FLOOR


CENT = Decimal("0.01")
FEE_RATE_CEILING = Decimal("0.10")
ORDER_BUDGET = Decimal("5")


@dataclass(frozen=True)
class PatientOrder:
    price: Decimal
    fee_per_share: Decimal
    quantity: int

    @property
    def cost_per_share(self):
        return self.price + self.fee_per_share


def plan_patient_order(reference, market):
    """Lock the limit and whole-share size without consulting the later tape."""
    quoted = Decimal(str(reference))
    if not quoted.is_finite():
        return None
    price = quoted.quantize(CENT, rounding=ROUND_FLOOR)
    if not 0 < price < 1:
        return None
    if market.get("minimum") is None or market.get("tick") is None:
        return None
    minimum = Decimal(str(market["minimum"]))
    tick = Decimal(str(market["tick"]))
    if not minimum.is_finite() or minimum <= 0 or not tick.is_finite() or tick <= 0:
        return None
    if price % tick or type(market.get("fees_enabled")) is not bool:
        return None
    if market["fees_enabled"]:
        schedule = market.get("fee") or {}
        if schedule.get("exponent") != 1 or schedule.get("rate") is None:
            return None
        venue_rate = Decimal(str(schedule["rate"]))
        if not venue_rate.is_finite() or not 0 <= venue_rate <= FEE_RATE_CEILING:
            return None
    # Use the same conservative fee allowance even on historical fee-free markets.
    fee = price * (1 - price) * FEE_RATE_CEILING
    quantity = int(ORDER_BUDGET / (price + fee))
    if quantity < minimum:
        return None
    return PatientOrder(price, fee, quantity)


def validate_tape(tape, condition, token):
    if tape.get("complete") is not True:
        raise ValueError(f"Incomplete sell tape for {condition}/{token}")
    if tape.get("condition") != condition or tape.get("token") != token:
        raise ValueError(f"Wrong sell tape for {condition}/{token}")
    if not isinstance(tape.get("trades"), list):
        raise ValueError(f"Missing sell prints for {condition}/{token}")


def trade_through(order, tape, *, condition, token, entered, expires, participation=1):
    """Count strict through-limit taker sells observed inside the order lifetime."""
    validate_tape(tape, condition, token)
    share = Decimal(str(participation))
    if not share.is_finite() or not 0 < share <= 1 or entered >= expires:
        raise ValueError("Invalid sell-tape participation or working interval")
    volume = Decimal(0)
    prints = 0
    for timestamp, price, size in tape["trades"]:
        if entered < timestamp < expires:
            price, size = Decimal(str(price)), Decimal(str(size))
            if not (price.is_finite() and size.is_finite() and 0 < price <= 1 and size > 0):
                raise ValueError(f"Invalid sell print for {condition}/{token}")
            if price < order.price:
                volume += size
                prints += 1
    return min(order.quantity, int(volume * share)), prints
