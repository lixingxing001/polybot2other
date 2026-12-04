import math
import sqlite3
import tempfile
import unittest
from pathlib import Path

from polybot2other.split_direction import SOURCE, TWAP
from polybot2other.twap_feed import MINUTE, SPOT, TwapFeed, check_rule, forecast

START = 1_800_000_000
END = START + 300


def ticks_at(stamp, last=100040.0):
    """31 minute marks have fifteen +a/-a changes apiece and sample sigma 50."""
    a = 50 * math.sqrt(29 / 30)
    first = stamp // MINUTE * MINUTE - 30 * MINUTE
    return [(t, last + (a if (t-first)//MINUTE % 2 else 0), t+50, 0)
            for t in range(first, stamp+1, 1000)]


class TwapModelCases(unittest.TestCase):
    def test_user_example_and_one_minute_boundary(self):
        for seconds, expected in [(120, .7558), (60, None)]:
            t = (END-seconds)*1000
            result = forecast(100000, END, t+110, ticks_at(t))
            self.assertAlmostEqual(result["sigma_dollar_min"], 50.0)
            self.assertEqual(result["sigma_changes"], 30)
            self.assertIsNone(result["observed_average"])
            self.assertEqual(result["as_of_ms"], t)
            self.assertAlmostEqual(result["projected_final_twap"], 100040.)
            if expected:
                self.assertAlmostEqual(result["p_up"], expected, places=4)
            else:
                self.assertAlmostEqual(result["remaining_sigma_dollars"], 50/math.sqrt(3))

    def test_final_minute_integrates_last_known_price_with_irregular_ticks(self):
        begin=(END-60)*1000
        t=begin+30_000
        ticks=[r for r in ticks_at(t) if r[0]<=begin]
        for stamp in range(begin+2000,t+1,2000):
            price=100040 if stamp<begin+10000 else 100100
            ticks.append((stamp,price,stamp+50,0))
        r=forecast(100000, END,t+200,ticks)
        self.assertEqual(r["known_seconds"],30)
        self.assertAlmostEqual(r["observed_average"],100080)
        self.assertAlmostEqual(r["projected_final_twap"],100090)
        self.assertAlmostEqual(r["remaining_sigma_dollars"],50*math.sqrt(.5**3/3))

    def test_gaps_snapshots_future_and_stale(self):
        t=(END-30)*1000
        rows=ticks_at(t)
        gap=[r for r in rows if not t-14_000<r[0]<t-9_000]
        self.assertIn("不连续",forecast(100000,END,t+200,gap)["reason"])
        gap=[r for r in rows if not t-95_500<=r[0]<=t-90_000]
        self.assertIn("边界行情",forecast(100000,END,t+200,gap)["reason"])
        self.assertIn("新鲜",forecast(100000,END,t+4050,rows)["reason"])
        self.assertIn("新鲜",forecast(100000,END,t+110,rows[:-1]+[(t,100040,t+50,1)])["reason"])
        baseline=forecast(100000,END,t+50,rows[:-1])
        rows[-1]=(t,200000,t+100,0)
        rows.append((t+1000,300000,t+1,0))
        self.assertEqual(baseline,forecast(100000,END,t+50,rows))
        self.assertIn("截止",forecast(100000,END,END*1000,ticks_at(END*1000))["reason"])

    def test_resolution_rule_change_is_not_accepted(self):
        raw={"resolutionSource":SOURCE,"description":'The time-weighted average price (TWAP) is '
             'greater than or equal to the price at the beginning. Otherwise, it will resolve to "Down".'}
        check_rule(raw)
        with self.assertRaises(ValueError):
            check_rule({**raw, "resolutionSource":SOURCE+"-unverified"})
        with self.assertRaises(ValueError):
            check_rule({**raw,"description":raw["description"].replace("or equal ","")})

    def test_real_adapter_uses_matching_contract_boundary_twap_and_instant_spot(self):
        t=(END-120)*1000
        market={"slug":"m","up":"1","down":"2","condition":"c","start":START,"end":END,"resolution_source":SOURCE}
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"live-accounts").mkdir()
            with sqlite3.connect(root/"polybot2other-real-btc.sqlite3") as db:
                db.execute("CREATE TABLE market_rounds (condition_id,up_token,down_token,started_at,ends_at,target_price,round_id,symbol)")
                db.execute("INSERT INTO market_rounds VALUES ('c','1','2',?,?,100000,'m','BTC')",(START,END))
            ref=root/"live-accounts/market.references.sqlite3"
            with sqlite3.connect(ref) as db:
                db.execute("CREATE TABLE reference_ticks (channel,source_ms,price,received_ms,snapshot)")
                db.executemany("INSERT INTO reference_ticks VALUES (?,?,?,?,?)",((SPOT,*r) for r in ticks_at(t)))
                db.execute("INSERT INTO reference_ticks VALUES (?,?,?,?,0)",(TWAP,START*1000,100000,START*1000+110))
                db.execute("INSERT INTO reference_ticks VALUES (?,?,?,?,0)",(TWAP,t,99950,t+100))
            feed=TwapFeed(root)
            result=feed.model(market,t+200)
            self.assertAlmostEqual(result["p_up"],.7558,places=4)
            self.assertEqual(result["spot"],100040.)
            self.assertIn("身份",feed.model({**market,"down":"3"},t+200)["reason"])
            with sqlite3.connect(ref) as db:
                db.execute("UPDATE reference_ticks SET price=99900 WHERE channel=? AND source_ms=?",(TWAP,START*1000))
            self.assertIn("未对上",feed.model(market,t+200)["reason"])
