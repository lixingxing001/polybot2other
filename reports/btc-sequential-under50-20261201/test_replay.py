from decimal import Decimal
import unittest

from market_data import Contract
from replay import QUANTITY, Wallet, simulate


def market(start=100, winner=0, resolution_delay=10):
    return Contract(f"btc-updown-5m-{start}", start, Decimal(".05"), 5, winner,
                    (start + 300 + resolution_delay) * 1000)


def frame(at, up, down, size=100):
    def side(ask):
        if ask is None:
            return None
        bid = round(ask - .02, 2)
        return [bid, size, ask, size, 5, at-100, at-10, ".01", [[ask,size]], [[bid,size]]]
    return side(up), side(down)


def book_series(start, quotes):
    return {(start+i)*1000: frame((start+i)*1000, *pair) for i, pair in enumerate(quotes)}


class SequentialBuyTests(unittest.TestCase):
    def test_both_49_can_lose_after_fees(self):
        frames = book_series(100, [(.49,.53),(.49,.53),(.53,.49),(.53,.49)])
        fills = simulate(market(), frames, "original", 1, .5)
        self.assertEqual([(x.side,x.status) for x in fills], [(0,"filled"),(1,"filled")])
        self.assertEqual(fills[1].sent, fills[0].arrival+1000)
        self.assertEqual(QUANTITY-sum(x.spent for x in fills), -94_820)
        self.assertEqual(len(simulate(market(), frames, "after_fees", 1, .5)),1)

    def test_exactly_50_is_ineligible_and_discount_can_lock_profit(self):
        frames = book_series(100, [(.50,.52),(.53,.48),(.53,.48),(.46,.56),(.46,.56)])
        self.assertEqual(simulate(market(), frames, "opening_quote", 1, .5),[])
        fills = simulate(market(), frames, "original", 1, .5)
        self.assertEqual([f.side for f in fills],[1,0])
        self.assertGreater(QUANTITY-sum(x.spent for x in fills),0)

    def test_unhedged_loser_loses_the_whole_cost(self):
        frames = book_series(100, [(.49,.53),(.48,.54),(.37,.65),(.10,.92)])
        m = market(winner=1)
        attempts = simulate(m, frames, "original", 1, .5)
        wallet = Wallet()
        wallet.record(m,frames,"original","base",attempts,"example")
        self.assertEqual(wallet.orders[0]["net"], -attempts[0].spent)
        self.assertEqual(wallet.summary()["single_definite"],1)

    def test_missing_second_arrival_stops_retries_and_bounds_the_pnl(self):
        frames = book_series(100, [(.49,.53),(.49,.53),(.55,.47),(.55,None),(.55,.47)])
        m = market(winner=1)
        attempts = simulate(m, frames, "original", 1, .5)
        self.assertEqual([x.status for x in attempts],["filled","unknown"])
        w = Wallet()
        w.record(m,frames,"original","base",attempts,"example")
        row = w.orders[0]
        self.assertEqual(row["lower_net"], -attempts[0].spent)
        self.assertEqual(row["upper_net"], QUANTITY-attempts[0].spent)

    def test_rejection_can_retry_only_after_ack_and_on_later_prices(self):
        frames = book_series(100, [(.49,.53),(.52,.50),(.48,.54),(.48,.54)])
        attempts = simulate(market(),frames,"original",1,.5)
        self.assertEqual([x.status for x in attempts],["rejected","filled"])
        self.assertEqual(attempts[1].sent, attempts[0].arrival+1000)


if __name__ == "__main__":
    unittest.main()
