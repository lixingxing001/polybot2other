"""Disposable Kelly Paper ledgers; no network, production writes or live client."""
from copy import deepcopy
from dataclasses import asdict, replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, RLock
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from polybot2other.config import Settings
from polybot2other.kelly_execution import (
    KEY_FIXED, KEY_010, KEY_025, KellyExecution, size_order,
)
from polybot2other.models import MarketRound, Signal
from polybot2other.paper_execution import ExecutionPolicy
from polybot2other.shared_market_inputs import MarketInputs
from polybot2other.storage import TradeStore


def book(price=.52, *, size=1000., minimum=1):
    return {"best_bid": price-.01, "best_ask": price, "tick_size": "0.01",
            "min_order_size": minimum, "asks": [{"price": price, "size": size}],
            "bids": [{"price": price-.01, "size": size}]}


ZERO_FEE = {"fee_rate": 0., "fee_exponent": 1, "tick_size": "0.01"}


class KellySizingTests(TestCase):
    def test_binary_formula_and_research_cap_are_separate(self):
        sized = size_order(book(), ZERO_FEE, .52, .55, 1000, 100, .25)
        self.assertTrue(sized["allowed"])
        self.assertAlmostEqual(sized["full_kelly"], .0625, places=5)
        self.assertEqual(sized["amount"], 5.)
        self.assertEqual(sized["used_fraction"], .005)

    def test_fractional_budget_is_requoted_with_actual_rounded_cost(self):
        small = size_order(book(.5), ZERO_FEE, .5, .51, 1000, 5, .1)
        larger = size_order(book(.5), ZERO_FEE, .5, .51, 1000, 5, .25)
        self.assertTrue(small["allowed"])
        self.assertTrue(larger["allowed"])
        self.assertAlmostEqual(small["amount"], 2, places=5)
        self.assertEqual(larger["amount"], 5)
        self.assertLessEqual(small["amount"], .1*small["full_kelly"]*1000+1e-10)
        self.assertLessEqual(small["quote"]["cash"], small["amount"])

    def test_positive_edge_required_even_for_fixed_control(self):
        for fraction in (None, .1, .25):
            for probability in (.52, .51):
                with self.subTest(fraction=fraction, p=probability):
                    result = size_order(book(), ZERO_FEE, .52, probability, 1000, 5, fraction)
                    self.assertFalse(result["allowed"])

    def test_market_fee_can_turn_nominal_edge_negative(self):
        info = {**ZERO_FEE, "fee_rate": .05}
        self.assertTrue(size_order(book(.5), ZERO_FEE, .5, .51, 1000, 5, None)["allowed"])
        result = size_order(book(.5), info, .5, .51, 1000, 5, None)
        self.assertFalse(result["allowed"])
        self.assertGreater(result["effective_cost"], .51)

    def test_budget_nav_cash_caps_and_minimum_never_force_larger_order(self):
        # Cash cap wins; a subminimum budget must remain unspent.
        result = size_order(book(.5), ZERO_FEE, .5, .8, 1000, 3.25, .25)
        self.assertEqual(result["amount"], 3.25)
        result = size_order(book(.5, minimum=5), ZERO_FEE, .5, .51, 1000, 5, .1)
        self.assertFalse(result["allowed"])
        self.assertEqual(result["amount"], 0)
        result = size_order(book(.5), ZERO_FEE, .5, .8, 100, 5, .25)
        self.assertFalse(result["allowed"])  # NAV cap $.50 < market minimum $1.

    def test_depth_and_bad_cost_input_rejected(self):
        self.assertFalse(size_order(book(size=2), ZERO_FEE, .52, .8, 1000, 5, .25)["allowed"])
        for value in (True, None, "0.6", float("nan"), float("inf"), -.1, 1.1, 10**1000):
            with self.subTest(p=value):
                self.assertFalse(size_order(book(), ZERO_FEE, .52, value, 1000, 5, .25)["allowed"])
        malformed = book(); malformed["asks"][0]["size"] = float("nan")
        self.assertFalse(size_order(malformed, ZERO_FEE, .52, .8, 1000, 5, .25)["allowed"])

    def test_multi_level_cost_not_best_ask_drives_sizing(self):
        levels = book(.5)
        levels["asks"] = [{"price": .5, "size": 2}, {"price": .6, "size": 100}]
        result = size_order(levels, ZERO_FEE, .6, .57, 1000, 5, None)
        self.assertFalse(result["allowed"])
        self.assertGreater(result["effective_cost"], .57)

    def test_fractional_limit_is_cost_bound_with_fees_and_multiple_levels(self):
        for info in (ZERO_FEE, {**ZERO_FEE, "fee_rate": .05}):
            for levels in ([{"price": .5, "size": 100}],
                           [{"price": .49, "size": 1}, {"price": .5, "size": 100}]):
                with self.subTest(info=info, levels=levels):
                    quotes = book(levels[0]["price"]); quotes["asks"] = levels
                    sized = size_order(quotes, info, .55, .53, 1000, 5, .1)
                    self.assertTrue(sized["allowed"], sized)
                    f = sized["amount"]/(.1*1000)
                    self.assertAlmostEqual(sized["effective_cost_ceiling"], (.53-f)/(1-f))
                    limit = sized["terms"]["limit"]
                    ideal_cost = limit+info["fee_rate"]*limit*(1-limit)
                    self.assertLessEqual(ideal_cost, sized["effective_cost_ceiling"]+1e-8)
                    self.assertLessEqual(sized["amount"], .1*sized["full_kelly"]*1000+1e-10)

    def test_sizing_skip_class_requires_known_valid_evidence(self):
        minimum = size_order(book(.5, minimum=5), ZERO_FEE, .5, .51, 1000, 5, .1)
        self.assertEqual(minimum["skip_class"], "policy")
        no_edge = size_order(book(.5), ZERO_FEE, .5, .49, 1000, 5, .1)
        self.assertEqual(no_edge["skip_class"], "policy")
        missing = book(.5); missing.pop("min_order_size")
        self.assertEqual(size_order(missing, ZERO_FEE, .5, .8, 1000, 5, .1)["skip_class"], "unavailable")


class KellyExecutionTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = 1800000100.
        timer = patch("time.time", side_effect=lambda: self.now)
        timer.start(); self.addCleanup(timer.stop)
        self.market = MarketRound("btc-updown-5m-1800000000", "BTC", 1800000000.,
                                  1800000300., 100, up_token="up", down_token="down")
        self.settings = Settings(db_path=self.root/"kelly.sqlite3", initial_balance=1000,
            live_trading_runtime_enabled=False, managed_live_enabled=False,
            market_scout_enabled=False, llm_super_agent_enabled=False)
        self.info = dict(ZERO_FEE)
        self.engines = []

    def frame(self):
        quotes = {}
        for side in ("Up", "Down"):
            quotes[side] = {**book(.5), "token_id": side.lower(), "source_ms": self.now*1000,
                            "received_ms": self.now*1000}
        reference = {"ready": True, "protocol_verified": True,
                     "latest": {"price.crypto": {"price": 100.1, "source_ms": self.now*1000},
                                "price.crypto.twap": {"price": 100.1, "source_ms": self.now*1000}}}
        return MarketInputs(self.market, reference, {}, quotes, self.now, "frame-"+str(self.now), None)

    def make(self, key=KEY_010, *, settings=None, path=None):
        path = path or self.root/(key+".sqlite3")
        store = TradeStore(path, 1000)
        self.addCleanup(store.conn.close)
        store.upsert_round(self.market)
        bot = SimpleNamespace(store=store, settings=settings or self.settings, _lock=RLock(),
                              paper_trading_paused=False, last_signal={}, _stop=Event())
        config = {"revision": 1, "mode": "PAPER_ONLY", "live_enabled": False,
                  "strategies": {key: {"enabled": True, "stake_dollars": 5,
                                       "max_open_trades": 2, "max_daily_loss": 0}}}
        instance = KellyExecution(bot, key, settings or self.settings, frame_reader=self.frame,
            info_reader=Mock(side_effect=AssertionError("No independent rule read")),
            book_reader=Mock(side_effect=AssertionError("No independent quote read")),
            config_reader=lambda: config, feed=SimpleNamespace(references=None),
            clock=lambda: self.now, policy=ExecutionPolicy(confirmation_seconds=12, depth_fraction=.5))
        self.engines.append(instance)
        return instance

    def opportunity(self, frame=None, *, p=.51, ident="common-1"):
        frame = frame or self.frame()
        signal = Signal("BTC", "Up", .8, .5, 10., "shared frozen signal")
        return {"opportunity_id": ident, "round_id": self.market.round_id, "side": "Up",
                "raw_score": .8, "decision_at": frame.observed_at, "snapshot_id": frame.snapshot_id,
                "signal": asdict(signal), "ceiling": .52,
                "probability": {"ready": True, "p_estimate": .6, "p_conservative": p}}

    def test_frozen_common_opportunity_sizes_without_rerunning_signal(self):
        frame = self.frame(); opportunity = self.opportunity(frame)
        engines = [self.make(key) for key in (KEY_FIXED, KEY_010, KEY_025)]
        original = deepcopy(opportunity)
        for engine in engines:
            self.assertIsNotNone(engine.submit_opportunity(frame, self.info, opportunity))
            engine.info_reader.assert_not_called(); engine.book_reader.assert_not_called()
        budgets = [e.pending()[0]["amount"] for e in engines]
        self.assertEqual(budgets[0], 5.)
        self.assertAlmostEqual(budgets[1], 2., places=5)
        self.assertEqual(budgets[2], 5.)
        self.assertEqual(opportunity, original)
        self.assertEqual(len({e.store.db_path for e in engines}), 3)

    def test_skip_is_persistent_once_only_even_if_later_probability_changes(self):
        engine = self.make(); frame = self.frame(); op = self.opportunity(frame, p=.49)
        self.assertIsNone(engine.submit_opportunity(frame, self.info, op))
        op["probability"]["p_conservative"] = .6
        self.assertIsNone(engine.submit_opportunity(frame, self.info, op))
        self.assertEqual(engine.store.paper_order_count(), 0)
        restarted = self.make(path=engine.store.db_path)
        self.assertIsNone(restarted.submit_opportunity(frame, self.info, op))
        self.assertEqual(restarted.snapshot()["kelly"]["attempts"], {"SKIPPED": 1})

    def test_round_protection_reservation_confirmation_and_official_cost(self):
        engine = self.make(); frame = self.frame()
        order_id = engine.submit_opportunity(frame, self.info, self.opportunity(frame))
        self.assertIsNotNone(order_id)
        self.assertAlmostEqual(engine.store.account()["cash_balance"], 998., places=5)
        self.assertIsNone(engine.submit_opportunity(frame, self.info, self.opportunity(frame, ident="other-frame")))
        self.now += 1.1; engine.poll()
        self.now += 11.; engine.poll()
        trades = engine.store.open_trades()
        self.assertEqual(len(trades), 1)
        self.assertAlmostEqual(trades[0]["stake"], 2, places=5)
        self.assertAlmostEqual(trades[0]["shares"], 4, places=5)
        stored = json.loads(engine.store.conn.execute("SELECT payload FROM paper_sim_orders").fetchone()[0])
        self.assertEqual(stored["kelly_opportunity_id"], "common-1")
        self.assertEqual(stored["r1_decision"]["opportunity"]["probability"]["p_conservative"], .51)
        # The newer second opportunity was skipped; locate the original matched one.
        detail = json.loads(engine.store.conn.execute("SELECT detail_json FROM kelly_opportunities WHERE opportunity_id='common-1'").fetchone()[0])
        self.assertAlmostEqual(detail["actual_arrival"]["effective_cost"], .5)
        self.assertIsNone(engine.submit_opportunity(self.frame(), self.info, self.opportunity(ident="later")))

    def test_no_ready_probability_no_order_and_raw_score_is_not_substituted(self):
        engine = self.make(); op = self.opportunity()
        op["probability"] = {"ready": False, "p_estimate": None, "p_conservative": None}
        self.assertIsNone(engine.submit_opportunity(self.frame(), self.info, op))
        self.assertEqual(engine.store.account()["cash_balance"], 1000)
        self.assertEqual(engine.store.paper_order_count(), 0)
        self.assertIn("保守概率", engine.last_event["message"])

    def test_frame_source_staleness_or_identity_mismatch_cannot_submit(self):
        engine = self.make()
        variants = [lambda f,o: o.update(snapshot_id="other"),
                    lambda f,o: o.update(decision_at=self.now+1),
                    lambda f,o: o.update(raw_score=.7),
                    lambda f,o: f.quotes["Up"].update(source_ms=self.now*1000-4000),
                    lambda f,o: o["probability"].update(p_conservative=.7)]
        for i, mutate in enumerate(variants):
            with self.subTest(case=i):
                frame = self.frame(); op = self.opportunity(frame, ident=str(i)); mutate(frame,op)
                self.assertIsNone(engine.submit_opportunity(frame, self.info, op))
        self.assertEqual(engine.store.paper_order_count(), 0)

    def test_live_flags_wrong_id_and_foreign_wallet_fail_before_any_order(self):
        for settings in (replace(self.settings, live_trading_runtime_enabled=True),
                         replace(self.settings, managed_live_enabled=True)):
            with self.subTest(settings=settings), self.assertRaisesRegex(ValueError, "PAPER_ONLY"):
                self.make(settings=settings)
        with self.assertRaisesRegex(ValueError, "账本 ID"):
            self.make("MAIN_R1_ADAPTIVE_PAPER_V1")
        engine = self.make(KEY_FIXED)
        with self.assertRaisesRegex(ValueError, "所有者"):
            self.make(KEY_025, path=engine.store.db_path)
        with self.assertRaises(ValueError):
            engine.decide()
        with self.assertRaises(ValueError):
            engine.enqueue_buy(None)
        with self.assertRaises(ValueError):
            engine.enqueue_sell(None)

    def test_same_opportunity_duplicate_does_not_double_reserve(self):
        engine = self.make(); frame = self.frame(); opportunity = self.opportunity(frame)
        self.assertIsNotNone(engine.submit_opportunity(frame, self.info, opportunity))
        cash = engine.store.account()["cash_balance"]
        self.assertIsNone(engine.submit_opportunity(frame, self.info, opportunity))
        self.assertEqual(engine.store.account()["cash_balance"], cash)
        self.assertEqual(engine.store.paper_order_count(), 1)

    def test_model_p_est_alias_and_recover_between_reserve_and_diagnostic_update(self):
        engine = self.make(); frame = self.frame(); op = self.opportunity(frame)
        op["probability"]["p_est"] = op["probability"].pop("p_estimate")
        ident = engine.submit_opportunity(frame, self.info, op)
        self.assertIsNotNone(ident)
        with engine.store.conn:
            engine.store.conn.execute("UPDATE kelly_opportunities SET status='EVALUATING',order_id=NULL")
        reopened = self.make(path=engine.store.db_path)
        row = reopened.snapshot()["kelly"]["last_attempt"]
        self.assertEqual(row["status"], "SUBMITTED")
        self.assertEqual(row["order_id"], ident)
        self.assertIsNone(reopened.submit_opportunity(frame, self.info, op))
        self.assertEqual(reopened.store.paper_order_count(), 1)
        self.assertAlmostEqual(reopened.store.account()["cash_balance"], 998, places=5)

    def test_skip_policy_is_distinct_from_technical_missing_evidence(self):
        engine = self.make()
        for i, (alter, expected) in enumerate((
                (lambda o: o["probability"].update(ready=False), "policy"),
                (lambda o: o["probability"].update(p_conservative=None), "unavailable"),
                (lambda o: o.update(snapshot_id="not-the-frame"), "unavailable"),
                (lambda o: o["probability"].update(p_conservative=.49), "policy"))):
            with self.subTest(case=i):
                frame = self.frame(); op = self.opportunity(frame, ident="class-"+str(i)); alter(op)
                self.assertIsNone(engine.submit_opportunity(frame, self.info, op))
                self.assertEqual(engine.snapshot()["kelly"]["last_attempt"]["detail"]["skip_class"], expected)
        for i, (valuation, reason, expected) in enumerate((
                ("verified", "exposure_limit", "policy"),
                ("unavailable", "exposure_limit", "unavailable"),
                ("verified", "unknown_guard_failure", "unavailable"))):
            with self.subTest(valuation=valuation, reason=reason):
                with patch.object(engine, "risk_checkpoint", return_value={
                        "allowed": False, "nav": 1000, "budget": 0,
                        "valuation_status": valuation, "reason": reason}):
                    frame = self.frame(); op = self.opportunity(frame, ident="risk-"+str(i))
                    self.assertIsNone(engine.submit_opportunity(frame, self.info, op))
                self.assertEqual(engine.snapshot()["kelly"]["last_attempt"]["detail"]["skip_class"], expected)

    def test_zero_edge_arrival_is_excluded_by_fractional_limit(self):
        engine = self.make(); frame = self.frame()
        self.assertIsNotNone(engine.submit_opportunity(frame, self.info, self.opportunity(frame)))
        self.assertEqual(engine.pending()[0]["limit"], .5)
        def worsened():
            current = self.frame()
            current.quotes["Up"].update(book(.51))
            return current
        engine.frame_reader = worsened
        self.now += 1.1; engine.poll()
        self.assertEqual(engine.store.open_trade_count(), 0)
        status = engine.store.conn.execute("SELECT status FROM paper_orders").fetchone()[0]
        self.assertEqual(status, "CANCELED")
        self.assertEqual(engine.store.account()["cash_balance"], 1000)

    def test_better_and_allowed_worse_arrivals_preserve_actual_fraction(self):
        for i, (p, price) in enumerate(((.51, .49), (.55, .52))):
            with self.subTest(p=p, price=price):
                engine = self.make(path=self.root/f"arrival-{i}.sqlite3")
                frame = self.frame()
                self.assertIsNotNone(engine.submit_opportunity(frame, self.info, self.opportunity(frame, p=p)))
                def changed(price=price):
                    current = self.frame(); current.quotes["Up"].update(book(price)); return current
                engine.frame_reader = changed
                self.now += 1.1; engine.poll()
                detail = engine.snapshot()["kelly"]["last_attempt"]["detail"]["actual_arrival"]
                self.assertEqual(detail["fraction_check"], "passed")
                self.assertLessEqual(detail["cash"], detail["actual_allowed_cash"]+1e-6)
                self.now += 12; engine.poll()
                self.assertEqual(engine.store.open_trade_count(), 1)

    def test_partial_fee_fill_is_kept_and_audited_on_actual_net_cost(self):
        engine = self.make(); frame = self.frame()
        info = {**ZERO_FEE, "fee_rate": .05}
        self.assertIsNotNone(engine.submit_opportunity(frame, info, self.opportunity(frame, p=.55)))
        def partial():
            current = self.frame(); current.quotes["Up"].update(book(.5, size=6)); return current
        engine.frame_reader = partial
        self.now += 1.1; engine.poll()
        matched = engine.pending()[0]["fill"]
        self.assertFalse(matched["full"])
        self.assertEqual(matched["shares"], 3)
        details = engine.snapshot()["kelly"]["last_attempt"]["detail"]["actual_arrival"]
        self.assertEqual(details["fraction_check"], "passed")
        self.assertAlmostEqual(details["effective_cost"], matched["cash"]/3)
        self.now += 12; engine.poll()
        trade, = engine.store.open_trades()
        self.assertEqual(trade["shares"], 3)
        self.assertEqual(trade["stake"], matched["cash"])
        self.assertEqual(engine.store.reserved_cash(), 0)

    def test_fraction_drift_halts_but_keeps_actual_fill(self):
        engine = self.make(); frame = self.frame()
        self.assertIsNotNone(engine.submit_opportunity(frame, self.info, self.opportunity(frame)))
        # Inject an execution-cost discrepancy after submission. It must remain
        # visible in the filled ledger, never disappear as a rejected sample.
        fill = {"cash": 2., "shares": 3.95, "price": 2/3.95, "notional": 2.,
                "fee": 0., "full": True, "levels": [{"price": 2/3.95, "shares": 3.95,
                    "notional": 2., "fee": 0., "cash_spent": 2.}]}
        self.now += 1.1
        with patch("polybot2other.main_r1_execution.sweep_book", return_value=fill):
            engine.poll()
        detail = engine.snapshot()["kelly"]["last_attempt"]["detail"]["actual_arrival"]
        self.assertEqual(detail["fraction_check"], "kelly_fraction_drift")
        self.assertIn("kelly_fraction_drift", engine.guard.snapshot()["persistent_halts"])
        self.now += 12; engine.poll()
        trade, = engine.store.open_trades()
        self.assertEqual(trade["shares"], 3.95)
        self.assertEqual(trade["stake"], 2)

    def _tiny_rounding_case(self, *, ident="tiny", path=None, key=KEY_025):
        engine = self.make(key, path=path)
        info = {"fee_rate": .05, "fee_exponent": 1, "tick_size": "0.0001"}
        frame = self.frame()
        frame.quotes["Up"].update({**book(.8497, size=100000, minimum=5), "tick_size": "0.0001"})
        op = self.opportunity(frame, p=.9399695271707056, ident=ident)
        op.update(ceiling=.9497)
        op["probability"]["p_estimate"] = .95
        self.assertIsNotNone(engine.submit_opportunity(frame, info, op))
        if key == KEY_025:
            self.assertEqual(engine.pending()[0]["limit"], .9357)
        def tiny():
            current = self.frame()
            current.quotes["Up"].update({**book(.9357, size=.001, minimum=5), "tick_size": "0.0001"})
            return current
        engine.frame_reader = tiny
        return engine

    def test_proven_tiny_fee_rounding_is_reported_without_erasing_or_halting(self):
        engine = self._tiny_rounding_case()
        self.now += 1.1; engine.poll()
        fill = engine.pending()[0]["fill"]
        self.assertEqual(fill["shares"], .0005)
        self.assertEqual(fill["cash"], .00047)
        detail = engine.snapshot()["kelly"]["last_attempt"]["detail"]["actual_arrival"]
        self.assertEqual(detail["fraction_check"], "rounding_only")
        self.assertTrue(detail["actual_fraction_drift"])
        self.assertAlmostEqual(detail["effective_cost"], .94)
        proof = detail["quantization"]
        self.assertLess(proof["unrounded_effective_cost"], .9399695271707056)
        self.assertLessEqual(abs(proof["cash_rounding_delta"]), proof["cash_rounding_bound"])
        self.assertEqual(engine.guard.snapshot()["persistent_halts"], [])
        self.assertEqual(engine.store.conn.execute("SELECT state FROM main_r1_round_locks").fetchone()[0], "CONSUMED")
        self.assertEqual(engine.store.conn.execute("SELECT count(*) FROM main_r1_decisions WHERE code='KELLY_ROUNDING_ONLY'").fetchone()[0], 1)
        self.now += 12; engine.poll()
        # The shared legacy helper hides <$0.01 dust from its list; inspect
        # the actual immutable ledger that this runner settles with direct SQL.
        trade, = engine.store.conn.execute("SELECT * FROM trades WHERE status='OPEN'").fetchall()
        self.assertEqual(trade["shares"], .0005)
        self.assertEqual(trade["stake"], .00047)

    def test_fixed_control_uses_identical_proven_rounding_treatment(self):
        engine = self._tiny_rounding_case(key=KEY_FIXED)
        self.now += 1.1; engine.poll()
        detail = engine.snapshot()["kelly"]["last_attempt"]["detail"]["actual_arrival"]
        self.assertEqual(detail["fraction_check"], "rounding_only")
        self.assertIsNone(detail["actual_fraction_drift"])
        self.assertTrue(detail["actual_edge_drift"])
        self.assertIsNone(detail["quantization"]["unrounded_allowed_cash"])
        self.assertEqual(engine.guard.snapshot()["persistent_halts"], [])
        self.now += 12; engine.poll()
        trade = engine.store.conn.execute("SELECT * FROM trades WHERE status='OPEN'").fetchone()
        self.assertEqual(trade["shares"], .0005)
        self.assertEqual(trade["stake"], .00047)

    def test_rounding_proof_does_not_remove_existing_halt_or_accept_bad_fee(self):
        engine = self._tiny_rounding_case()
        engine.guard.halt("independent_existing_halt", now=self.now)
        self.now += 1.1; engine.poll()
        self.assertEqual(engine.guard.snapshot()["persistent_halts"], ["independent_existing_halt"])
        # A reported extra micro-dollar is no longer the exact prescribed
        # rounded fee; a plausible-looking tiny amount must not bypass guards.
        malformed = deepcopy(engine.pending()[0]["fill"])
        malformed.update(fee=.000003, cash=.000471)
        malformed["levels"][0].update(fee=.000003, cash_spent=.000471)
        order = engine.pending()[0]
        self.assertEqual(engine._actual_fraction_check(order, malformed)["fraction_check"], "kelly_fraction_drift")
        engine._consume(order, malformed)
        halts = engine.guard.snapshot()["persistent_halts"]
        self.assertIn("independent_existing_halt", halts)
        self.assertIn("kelly_fraction_drift", halts)
        self.assertIn("net_edge_drift", halts)

    def test_rounding_evidence_rejects_wrong_aggregate_or_unrounded_real_drift(self):
        engine = self._tiny_rounding_case()
        self.now += 1.1; engine.poll()
        order = engine.pending()[0]; fill = order["fill"]
        for field, value in (("shares", .000501), ("cash", .000471), ("notional", .000467)):
            with self.subTest(field=field):
                invalid = {**fill, field: value}
                self.assertIsNone(engine._rounding_evidence(order, invalid, .9399695271707056, 1000))
        # Rounding still matches every level, but the economic cost no longer
        # clears this lower conservative probability. It cannot be excused.
        changed = deepcopy(order)
        changed["r1_decision"]["net_edge"]["score"] = .938
        self.assertEqual(engine._actual_fraction_check(changed, fill)["fraction_check"], "kelly_fraction_drift")
