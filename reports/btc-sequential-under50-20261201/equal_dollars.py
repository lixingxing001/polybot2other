"""Size the same sequential rule in dollars: at most $10 all-in for each side.

Use the project's market-buy terms, signed notional and FOK matching. Both
requests may consume different numbers of shares. Compute redemption from the
winning side's actual shares and round historical taker fees at each price.
"""
from dataclasses import dataclass
from collections import defaultdict
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
import gzip
import json
import sys

from market_data import HERE, official_receipts, read_hour
from protocol import BASKET_USD, SCENARIOS, hours
from replay import HALF, SCALE, Wallet, valid_book
from polybot2other.copy_market import fee_for
from polybot2other.paper_execution import QuotedOrderUnavailable, buy_terms, sweep_book
from polybot2other.tail_market import units

LEG_USD = BASKET_USD // 2


@dataclass(frozen=True)
class CashAttempt:
    side: int
    sent: int
    arrival: int
    limit: int
    notional: float
    status: str
    shares_micro: int = 0
    spent: int = 0
    fee: int = 0

    @property
    def max_shares_micro(self):
        # Upper funding bound only; the smallest supported venue price is $0.0001.
        return LEG_USD * 10_000 * SCALE

    def reserved_cost(self, rate):
        return LEG_USD * SCALE


def offers(book, fraction, limit):
    return dict(tick_size=book[7], min_order_size=book[4], best_ask=book[2],
                asks=[dict(price=p, size=q*fraction) for p, q in book[8] if p <= limit + 1e-12])


def cash_round(market, frames, policy, delay, fraction, earliest_ms=0):
    latency = delay*1000
    ready = max(market.start*1000, earliest_ms)
    close = (market.start+300)*1000
    first = None
    attempts = []
    previous = [-1, -1]
    for now, sides in frames.items():
        if now < ready:
            continue
        if now+latency >= close:
            break
        candidates = sorted((i for i, b in enumerate(sides) if i != first and valid_book(b, now)
                             and b[2] < .5 and b[5] > previous[i]), key=lambda i: (sides[i][2], i))
        for i in candidates:
            book = sides[i]
            tick = units(book[7])
            limit = (HALF-1)//tick*tick
            info = dict(fee_rate=float(market.rate), fee_exponent=1, tick_size=book[7])
            try:
                order = buy_terms(LEG_USD, limit/SCALE, info, offers(book, fraction, limit/SCALE))
            except QuotedOrderUnavailable:
                continue
            notional = order["notional_budget"]
            arrival = now+latency
            current = frames.get(arrival, (None,None))[i]
            args = (i, now, arrival, limit, notional)
            if not valid_book(current, arrival) or min(current[5:7]) <= now:
                attempts.append(CashAttempt(*args, "unknown"))
                return attempts
            fill = None
            if limit % units(current[7]) == 0:
                fill = sweep_book(offers(current,fraction,limit/SCALE), "BUY", limit/SCALE, info,
                                  notional_budget=notional)
            if fill is not None and fill["full"] and fill["shares"] >= current[4]:
                qty = units(fill["shares"])
                fee = sum(fee_for(units(x["shares"]), units(x["price"]), (market.rate,1)) for x in fill["levels"])
                spent = units(fill["notional"]) + fee
                assert 0 < spent <= LEG_USD*SCALE
                attempts.append(CashAttempt(*args, "filled", qty, spent, fee))
                if first is not None:
                    return attempts
                first = i
            else:
                attempts.append(CashAttempt(*args, "rejected"))
                previous[i] = current[5]
            ready = arrival+latency
            break
    return attempts


def main():
    labels = official_receipts()
    wallets = {s: Wallet() for s in SCENARIOS}
    for cohort, stamp in hours():
        for market, frames in read_hour(stamp,labels):
            for name, w in wallets.items():
                attempts = cash_round(market, frames, "original", *SCENARIOS[name])
                w.record(market, frames, "original", name, attempts, cohort, replay_round=cash_round)
    with gzip.open(HERE/"dollar-orders.json.gz","wt") as output:
        json.dump({s:w.orders for s,w in wallets.items()},output,separators=(",",":"))
    results = {}
    for name, wallet in wallets.items():
        s = wallet.summary()
        results[name] = {k:s[k] for k in ("fills","entered","two_fills","two_positive","two_negative",
            "confirmed_wins","fees","two_net","single_net","net","ending_balance","realized_drawdown",
            "unknown_first","single_with_unknown_second")}
        results[name]["insufficient_cash"] = wallet.skips_cash
    (HERE/"equal-dollars.json").write_text(json.dumps(results,indent=2)+"\n")
    print(results)


def verify():
    with gzip.open(HERE/"dollar-orders.json.gz", "rt") as f:
        records = json.load(f)
    by_market = defaultdict(list)
    for name, orders in records.items():
        for order in orders:
            by_market[order["market"]].append((name,order))
    labels = official_receipts()
    checked = 0
    max_error = 0
    pnl = defaultdict(int)
    for _, stamp in hours():
        for market, frames in read_hour(stamp, labels):
            for name, order in by_market.pop(market.slug, []):
                latency, fraction = SCENARIOS[name]
                spent = payout = 0
                open_sides = set()
                last_ack = 0
                for a in order["attempts"]:
                    side, sent, arrival = a["side"], a["sent"], a["arrival"]
                    assert side not in open_sides and sent >= last_ack
                    assert arrival == sent+1000*latency and arrival < (market.start+300)*1000
                    last_ack = arrival+1000*latency
                    requested = (Decimal(LEG_USD) / (1+market.rate)).quantize(Decimal(".01"), rounding=ROUND_FLOOR)
                    assert requested == Decimal(str(a["notional"]))
                    arrival_book = frames.get(arrival, (None,None))[side]
                    if not arrival_book or min(arrival_book[5:7]) <= sent or min(arrival_book[5:7]) < arrival-3000:
                        assert a["status"] == "unknown" and a == order["attempts"][-1]
                        continue
                    remaining = requested
                    shares = gross = fee = 0
                    for price, size in arrival_book[8]:
                        price, size = Decimal(str(price)), Decimal(str(size))
                        if price*SCALE > a["limit"] or remaining <= Decimal(".000001"):
                            break
                        available = size*Decimal(str(fraction))
                        take = min(available,remaining/price).quantize(Decimal(".000001"),rounding=ROUND_FLOOR)
                        cost = take*price
                        charge = (take*market.rate*price*(1-price)).quantize(Decimal(".00001"),rounding=ROUND_HALF_UP)
                        shares += int(take*SCALE)
                        gross += int((cost*SCALE).to_integral_value())
                        fee += int(charge*SCALE)
                        remaining -= cost
                    matched = (remaining <= Decimal(".00001") and shares >= market.minimum*SCALE
                               and a["limit"] % units(arrival_book[7]) == 0)
                    assert (a["status"] == "filled") == matched
                    if matched:
                        open_sides.add(side)
                        max_error = max(max_error, abs(a["spent"] - (gross + fee)), abs(a["shares_micro"]-shares))
                        checked += 1
                        payout += a["shares_micro"] if side == market.winner else 0
                        spent += a["spent"]
                assert order["net"] == payout-spent
                pnl[name] += order["net"]
    result = json.loads((HERE/"equal-dollars.json").read_bytes())
    assert not by_market and max_error <= 30
    assert all(pnl[k] == round(v["net"]*SCALE) for k,v in result.items())
    output = dict(fills=checked, max_reprice_difference_micro_units=max_error)
    (HERE/"dollar-verification.json").write_text(json.dumps(output,indent=2)+"\n")
    print(output)


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        verify()
    else:
        main()
