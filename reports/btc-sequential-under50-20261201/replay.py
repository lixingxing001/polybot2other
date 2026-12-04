"""Replay the under-50-cent sequence with actual token books, fees and a funded wallet."""
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from functools import lru_cache
import gzip
import hashlib
import heapq
import json

from market_data import HERE, SIDES, official_receipts, read_hour
from protocol import BASKET_USD, MAX_BOOK_AGE_MS, POLICIES, SCENARIOS, SHARES, START_USD, hours
from polybot2other.btc_nested_pair import Ask, fill_leg
from polybot2other.copy_ledger import buy_cost
from polybot2other.copy_market import fee_for
from polybot2other.tail_market import SCALE, units

QUANTITY = SHARES * SCALE
BUDGET = BASKET_USD * SCALE
HALF = SCALE // 2


@lru_cache(maxsize=None)
def cost_at(price, rate):
    return buy_cost(QUANTITY, price, (rate, 1))


def valid_book(book, now):
    return (book and 0 <= now - book[5] <= MAX_BOOK_AGE_MS and 0 <= now - book[6] <= MAX_BOOK_AGE_MS
            and 0 < book[0] < book[2] < 1)


@lru_cache(maxsize=4096)
def max_limit(tick, rate, first_cost, fee_gate):
    high = (HALF - 1) // tick
    if fee_gate:
        low = 0
        while low < high:
            middle = (low + high + 1) // 2
            if first_cost + cost_at(middle * tick, rate) < QUANTITY:
                low = middle
            else:
                high = middle - 1
        return low * tick
    return high * tick


def execute(book, limit, rate, fraction):
    """Return all-in cost and fee in microdollars for all shares, or a confirmed FOK miss."""
    ask = units(book[2])
    if ask > limit or SHARES < book[4]:
        return None
    if book[3] * fraction >= SHARES:
        return cost_at(ask, rate), fee_for(QUANTITY, ask, (rate, 1))
    assert len(book) == 10 and book[8][0] == book[2:4]
    quote = Ask("", limit, book[3], book[4], rate, book[5])
    return fill_leg(quote, SHARES, cost_at(limit, rate), book[8], fraction)


@dataclass(frozen=True)
class Attempt:
    side: int
    sent: int
    arrival: int
    limit: int
    status: str
    spent: int = 0
    fee: int = 0

    @property
    def shares_micro(self):
        return QUANTITY if self.status == "filled" else 0

    @property
    def max_shares_micro(self):
        return QUANTITY

    def reserved_cost(self, rate):
        return cost_at(self.limit, rate)


def simulate(market, frames, policy, delay, fraction, earliest_ms=0):
    delay_ms = 1000 * delay
    end = (market.start + 300) * 1000
    ready = max(market.start * 1000, earliest_ms)
    entered = None
    first_cost = 0
    previous_quote = [-1, -1]
    attempts = []
    for now, observed in frames.items():
        if now < ready:
            continue
        if now + delay_ms >= end:
            break
        candidates = [i for i in range(2) if valid_book(observed[i], now)]
        opening = policy == "opening_quote" and entered is None
        if opening and len(candidates) != 2:
            continue
        if entered is not None:
            candidates = [i for i in candidates if i != entered]
        candidates.sort(key=lambda i: (observed[i][2], i))
        for side in candidates:
            signal = observed[side]
            if signal[2] >= .5 or signal[5] <= previous_quote[side]:
                continue
            tick = units(signal[7])
            assert tick > 0 and units(signal[2]) % tick == 0
            limit = max_limit(tick, market.rate, first_cost, policy == "after_fees" and entered is not None)
            if limit < units(signal[2]) or SHARES * limit < SCALE:
                continue
            preview = execute(signal, limit, market.rate, fraction)
            if not preview or preview[0] - preview[1] < SCALE:
                continue
            arrival = now + delay_ms
            current = frames.get(arrival, (None, None))[side]
            if (not valid_book(current, arrival) or current[5] <= now or current[6] <= now):
                attempts.append(Attempt(side, now, arrival, limit, "unknown"))
                return attempts
            # A changed tick can invalidate the order signed at the old precision.
            fill = execute(current, limit, market.rate, fraction) if limit % units(current[7]) == 0 else None
            if fill is None:
                attempts.append(Attempt(side, now, arrival, limit, "rejected"))
                previous_quote[side] = current[5]
                if opening:
                    return attempts
            else:
                attempts.append(Attempt(side, now, arrival, limit, "filled", *fill))
                if entered is not None:
                    assert entered != side and first_cost + fill[0] <= BUDGET
                    if policy == "after_fees":
                        assert first_cost + fill[0] < QUANTITY
                    return attempts
                entered = side
                first_cost = fill[0]
            ready = arrival + delay_ms
            break
        else:
            if opening:
                return attempts
    return attempts


def dollars(value):
    return value / SCALE


class Wallet:
    def __init__(self, uncertain="net"):
        self.uncertain = uncertain
        self.free = START_USD * SCALE
        self.reserves = []
        self.orders = []
        self.skips_cash = 0
        self.delayed_for_cash = 0

    def release_through(self, through):
        while self.reserves and self.reserves[0][0] <= through:
            self.free += heapq.heappop(self.reserves)[1]

    def record(self, market, frames, policy, scenario, attempts, cohort, replay_round=simulate):
        if not attempts:
            return
        sent = attempts[0].sent
        self.release_through(sent)
        end = (market.start + 300) * 1000
        if self.free < BUDGET:
            # Wait only for earlier positions' actual cash flows. A first-quote
            # entry is already missed if it could not be funded on that quote.
            while policy != "opening_quote" and self.reserves and self.reserves[0][0] < end:
                ready = self.reserves[0][0]
                self.release_through(ready)
                if self.free >= BUDGET:
                    attempts = replay_round(market, frames, policy, *SCENARIOS[scenario], earliest_ms=ready)
                    self.delayed_for_cash += bool(attempts)
                    break
            if self.free < BUDGET or not attempts:
                self.skips_cash += 1
                return
        confirmed = [a for a in attempts if a.status == "filled"]
        unknown = [a for a in attempts if a.status == "unknown"]
        assert len(unknown) <= 1 and len({a.side for a in confirmed + unknown}) == len(confirmed + unknown)
        spent = sum(a.spent for a in confirmed)
        fees = sum(a.fee for a in confirmed)
        net = sum((a.shares_micro if a.side == market.winner else 0) - a.spent
                  for a in confirmed)
        lower = upper = net
        unknown_reserve = 0
        if unknown:
            a = unknown[0]
            unknown_reserve = a.reserved_cost(market.rate)
            if a.side == market.winner:
                upper += a.max_shares_micro
            else:
                lower -= unknown_reserve
        committed = spent + unknown_reserve
        assert committed <= BUDGET
        assert BUDGET + lower >= 0
        self.free -= BUDGET
        ack = attempts[-1].arrival + SCENARIOS[scenario][0]*1000
        finished = len(confirmed) == 2 or unknown or (policy == "opening_quote" and not confirmed)
        free_at = ack if finished else max(ack, end)
        chosen = {"net": net, "lower_net": lower, "upper_net": upper}[self.uncertain]
        heapq.heappush(self.reserves, (free_at, BUDGET - committed))
        heapq.heappush(self.reserves, (max(market.settled_ms, free_at), committed + chosen))
        self.orders.append(dict(market=market.slug, cohort=cohort, settled_ms=market.settled_ms,
                                winner=SIDES[market.winner], confirmed=len(confirmed), unknown=len(unknown),
                                spent=spent, fees=fees, net=net, lower_net=lower, upper_net=upper,
                                attempts=[asdict(a) for a in attempts]))

    def summary(self, cohort=None):
        rows = [o for o in self.orders if cohort is None or o["cohort"] == cohort]
        events = defaultdict(int)
        totals = Counter()
        for row in rows:
            filled, unknown, net = row["confirmed"], row["unknown"], row["net"]
            complete = filled == 2
            definite = filled > 0 and not unknown
            totals["fills"] += filled
            totals["entered"] += filled > 0
            totals["two_fills"] += complete
            totals["two_positive"] += complete and net > 0
            totals["two_negative"] += complete and net < 0
            totals["two_net"] += net if complete else 0
            totals["single_definite"] += filled == 1 and not unknown
            totals["single_definite_net"] += net if filled == 1 and not unknown else 0
            totals["single_definite_wins"] += filled == 1 and not unknown and net > 0
            totals["single_net"] += net if filled == 1 else 0
            totals["single_with_unknown_second"] += filled == 1 and bool(unknown)
            totals["unknown_first"] += filled == 0 and bool(unknown)
            totals["wins_definite"] += definite and net > 0
            totals["settled_definite"] += definite
            totals["confirmed_wins"] += filled > 0 and net > 0
            totals["fees"] += row["fees"]
            totals["net"] += net
            totals["lower_net"] += row["lower_net"]
            totals["upper_net"] += row["upper_net"]
            events[row["settled_ms"]] += net
        balance = high = draw = 0
        for _, gain in sorted(events.items()):
            balance += gain
            high = max(high, balance)
            draw = max(draw, high - balance)
        if cohort is None:
            assert self.free + sum(r for _, r in self.reserves) == START_USD * SCALE + totals[self.uncertain]
        monetary = ("two_net", "single_definite_net", "single_net", "fees", "net", "lower_net", "upper_net")
        counts = ("fills", "entered", "two_fills", "two_positive", "two_negative", "single_definite",
                  "single_with_unknown_second", "single_definite_wins", "unknown_first", "wins_definite",
                  "settled_definite", "confirmed_wins")
        return dict(**{k: totals[k] for k in counts}, **{k: dollars(totals[k]) for k in monetary},
                    ending_balance=dollars(START_USD*SCALE + totals[self.uncertain]), realized_drawdown=dollars(draw),
                    signals=len(rows))


def main():
    labels = official_receipts()
    wallets = {(p, s): Wallet() for p in POLICIES for s in SCENARIOS}
    cash_sensitivity = {(s, convention): Wallet(convention) for s in SCENARIOS for convention in ("lower_net","upper_net")}
    fresh_wallets = defaultdict(Wallet)
    coverage = defaultdict(Counter)
    for count, (cohort, stamp) in enumerate(hours(), 1):
        for market, frames in read_hour(stamp, labels):
            assert cost_at(HALF, market.rate) * 2 <= BUDGET
            assert list(frames) == sorted(frames)
            c = coverage[cohort]
            c["markets"] += 1
            c["markets_with_books"] += bool(frames)
            for (policy, scenario), wallet in wallets.items():
                attempts = simulate(market, frames, policy, *SCENARIOS[scenario])
                wallet.record(market, frames, policy, scenario, attempts, cohort)
                if policy == "original":
                    fresh_wallets[(cohort, scenario)].record(market, frames, policy, scenario, attempts, cohort)
                    for convention in ("lower_net", "upper_net"):
                        cash_sensitivity[(scenario, convention)].record(market, frames, policy, scenario, attempts, cohort)
        if count % 24 == 0:
            print("Replayed archive hours", count, flush=True)
    with gzip.open(HERE / "orders.json.gz", "wt") as output:
        json.dump({p + "_" + s: w.orders for (p, s), w in wallets.items()}, output, separators=(",", ":"))
    result = dict(protocol_sha256=hashlib.sha256((HERE / "protocol.py").read_bytes()).hexdigest(),
                  coverage=dict(coverage), scenarios={}, independent_windows={}, funding_sensitivity={})
    for (p, s), w in wallets.items():
        result["scenarios"][p + "_" + s] = dict(full=w.summary(), insufficient_cash=w.skips_cash, delayed_for_cash=w.delayed_for_cash,
                                                cohorts={key: w.summary(key) for key in coverage})
    for (cohort, s), w in fresh_wallets.items():
        result["independent_windows"][cohort + "_" + s] = w.summary()
    for (s, convention), w in cash_sensitivity.items():
        result["funding_sensitivity"][s + "_" + convention] = dict(ending_balance=w.summary()["ending_balance"],
            insufficient_cash=w.skips_cash, delayed_for_cash=w.delayed_for_cash)
    (HERE / "results.json").write_text(json.dumps(result, indent=2) + "\n")
    for k, row in result["scenarios"].items():
        print(k, row["full"], "capital skips", row["insufficient_cash"], flush=True)


if __name__ == "__main__":
    main()
