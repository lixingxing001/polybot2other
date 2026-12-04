import importlib.util
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from polybot2other.tail_patient import plan_patient_order, trade_through


def cached(**updates):
    return {"minimum": 5, "tick": ".001", "fees_enabled": True,
            "fee": {"rate": ".01", "exponent": 1}, "condition": "a", "token": "no",
            "complete": True, "trades": [], **updates}


class PatientRulesTest(unittest.TestCase):
    def test_order_uses_whole_shares_and_stressed_fees(self):
        order = plan_patient_order(".05999", cached())
        self.assertEqual((order.price, order.fee_per_share, order.quantity),
                         (Decimal(".05"), Decimal(".00475"), 91))
        self.assertLessEqual(order.cost_per_share * order.quantity, 5)
        self.assertGreater(order.cost_per_share * (order.quantity+1), 5)
        self.assertEqual(plan_patient_order(".05999", cached(fees_enabled=False, fee=None)), order)
        self.assertIsNone(plan_patient_order(".051", cached(minimum=92)))
        self.assertIsNone(plan_patient_order(".051", cached(tick=".02")))
        self.assertIsNone(plan_patient_order(".051", cached(fee={"rate": ".11", "exponent": 1})))
        self.assertIsNone(plan_patient_order(".009", cached()))

    def test_trade_through_rejects_equal_price_and_both_time_boundaries(self):
        order = plan_patient_order(".05999", cached())
        tape = cached(trades=[[100, ".03", "50"], [101, ".05", "50"], [102, ".051", "50"],
                              [103, ".049", "5.9"], [104, ".04", "2.2"], [110, ".03", "50"]])
        kwargs=dict(condition="a", token="no", entered=100, expires=110)
        self.assertEqual(trade_through(order,tape,participation=".25",**kwargs), (2,2))
        tape["trades"].append([105,".01","999"])
        self.assertEqual(trade_through(order,tape,**kwargs),(91,3))

    def test_missing_incomplete_or_wrong_tapes_never_count(self):
        order = plan_patient_order(".05", cached())
        for tape in (cached(complete=False),cached(complete="true"),cached(token="yes"),
                     cached(condition="b"),cached(trades=None)):
            with self.subTest(tape=tape), self.assertRaises(ValueError):
                trade_through(order,tape,condition="a",token="no",entered=100,expires=110)

    def test_fetch_rejects_paginated_archive_truncation_without_caching_it(self):
        path=Path(__file__).resolve().parents[1]/"reports/strategy-optimization-20261129/tail/patient.py"
        spec=importlib.util.spec_from_file_location("tail_patient_study",path)
        study=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(study)
        meta=dict(slug="example",conditionId="a",clobTokenIds='["yes","no"]',outcomes='["Yes","No"]',
                  outcomePrices='["0","1"]',closed=True,umaResolutionStatus="resolved")
        pages=[{"data":[],"pagination":{"has_more":True,"next_cursor":str(i)}} for i in range(40)]
        signal=dict(slug="example",condition="a",token="no",cut=100,closed=10000,pay=1)
        with tempfile.TemporaryDirectory() as tmp, patch.object(study,"CACHE",Path(tmp)), patch.object(study,"get",side_effect=[meta,*pages]):
            with self.assertRaisesRegex(ValueError,"Incomplete tape"):
                study.fetch_signal(signal)
            self.assertEqual(list(Path(tmp).iterdir()),[])


if __name__=="__main__":
    unittest.main()
