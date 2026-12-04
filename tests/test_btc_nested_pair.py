from decimal import Decimal
import unittest

from polybot2other.btc_nested_pair import (
    Ask, covered_sides, fill_leg, middle_lower_bound, order_at_asks, size_single_leg, widen_covered_limits,
)
from polybot2other.tail_market import SCALE


class NestedThresholdPaperTests(unittest.TestCase):
    def test_equal_and_interior_settlement(self):
        for strikes in [(100, 110), (110, 100), (100, 100)]:
            sides = covered_sides(*strikes)
            for ending in [99, 100, 105, 110, 111]:
                winners = sum(s == ("Up" if ending >= k else "Down") for s,k in zip(sides,strikes))
                self.assertEqual(winners, 1 + (min(strikes) <= ending < max(strikes)))

    def test_order_budget_and_independent_fok(self):
        quotes = (Ask("15u", 480000, 40, 5, Decimal(".05"), 0),
                  Ask("5d", 460000, 70, 5, Decimal(".05"), 0))
        order = order_at_asks(quotes, .99, 20*SCALE, .5)
        self.assertEqual(order.shares, 20)
        self.assertLessEqual(sum(order.reserves), 20*SCALE)
        self.assertIsNone(fill_leg(quotes[0],20,order.reserves[0],[(.48,39.99)],.5))
        self.assertEqual(fill_leg(quotes[1],20,order.reserves[1],[(.46,40)],.5),
                         (9_448_400, 248_400))
        self.assertIsNone(order_at_asks(quotes,.95,20*SCALE,.5))
        self.assertIsNone(order_at_asks(quotes,.99,SCALE,.5))

    def test_market_minimum_and_one_dollar_per_leg(self):
        quotes = (Ask("15u", 9000, 4000, 5, Decimal(".05"), 0),
                  Ask("5d", 960000, 80, 5, Decimal(".05"), 0))
        self.assertIsNone(order_at_asks(quotes,.99,20*SCALE,.5))
        # Sub-cent prices stay exact when a sufficiently large, separately funded order permits them.
        self.assertEqual(fill_leg(quotes[0], 200, 2*SCALE, [(.009, 200)], 1),
                         (1_889_190,89_190))

    def test_middle_counts_lower_strike_ties_and_excludes_upper_ties(self):
        days = [[0.]*75+[1.]*25, [0.]*70+[1.]*30]
        bound = middle_lower_bound(days,100,101,100,1)
        self.assertTrue(.6 < bound < .7)
        self.assertEqual(middle_lower_bound(days,100,100,100,1),0.)
        self.assertIsNone(middle_lower_bound([[0.]*49,days[1]],100,101,100,1))

    def test_rounded_up_limits_still_cover_the_total_cost(self):
        quotes = (Ask("15d", 480000, 200, 5, Decimal(".05"), 0),
                  Ask("5u", 400000, 200, 5, Decimal(".05"), 0))
        original = order_at_asks(quotes, .99, 20*SCALE,.5)
        widened = widen_covered_limits(original,(10000,1000),20*SCALE,.5)
        a,b = widened.quotes
        self.assertGreater(a.price,quotes[0].price)
        self.assertGreater(b.price,quotes[1].price)
        self.assertEqual((a.price%10000,b.price%1000),(0,0))
        self.assertLessEqual(sum(widened.reserves),990000*widened.shares)
        self.assertLessEqual(sum(widened.reserves),20*SCALE)

    def test_directional_budget_buys_only_one_token(self):
        leg = Ask("15d", 480000, 1000, 5, Decimal(".05"), 0)
        qty,reserve = size_single_leg(leg,20*SCALE,.5)
        self.assertEqual(qty,40)
        self.assertEqual(reserve,19_699_200)
        self.assertIsNone(size_single_leg(leg,SCALE,.5))
