"""只使用临时账本和模拟交易所，检查优化版共用设置的保存、预留和复查。"""
from dataclasses import replace
import json
from unittest import TestCase
from unittest.mock import Mock

import test_managed_live as live
import test_paper_execution as paper
from polybot2other.managed_live_store import ManagedLiveStore, OPTIMIZED_LIVE as KEY


def settings(stake=10, principal=100):
    return {"stake_dollars": stake, "principal_dollars": principal, "max_open_trades": 2, "max_daily_loss": 20}


class SharedLiveBudgetTests(TestCase):
    setUp = live.ManagedLiveTests.setUp

    def turn_on(self, **values):
        return self.manager.update_settings({"enabled": True, "strategies": {KEY: {"enabled": True, **settings(**values)}}})

    def test_legacy_saved_amount_survives_migration_and_repeated_reopen(self):
        config = self.turn_on()["settings"]
        rule = config["strategies"][KEY]
        del rule["principal_dollars"]
        baseline = self.store.optimized_capital()["started_at"]
        with self.store.conn:
            self.store.conn.execute("UPDATE live_config SET json=? WHERE id=1", (json.dumps(config),))
        migrated = ManagedLiveStore(self.store.path)
        self.addCleanup(migrated.conn.close)
        self.assertEqual(migrated.config()["strategies"][KEY], {**rule, "principal_dollars": 100})
        self.assertTrue(migrated.config()["enabled"])
        self.assertEqual(migrated.optimized_capital()["max_order"], 10)
        saved = migrated.update_config({"strategies": {KEY: {"principal_dollars": 175.25, "stake_dollars": 7.23}}})
        again = ManagedLiveStore(self.store.path)
        self.addCleanup(again.conn.close)
        self.assertEqual(again.config(), saved)
        capital = again.optimized_capital()
        self.assertEqual((capital["principal"], capital["max_order"], capital["started_at"]), (175.25, 7.23, baseline))

    def test_v1_both_evaluations_and_reservation_match_card(self):
        before = self.store.config()["strategies"]["MAIN"]
        result = self.turn_on(principal=200)
        row = next(v for v in result["variants"] if v["variant_id"] == KEY)
        capital = row["capital"]
        self.assertEqual((capital["principal"], capital["spendable"], capital["max_order"]), (200, 100, 10))
        self.assertEqual(result["settings"]["strategies"]["MAIN"], before)
        self.manager.tick()
        self.manager.tick()
        calls = self.manager.signals.evaluate.call_args_list
        self.assertGreaterEqual(len(calls), 2)
        self.assertTrue(all(c.args[1]["stake_dollars"] == 10 for c in calls))
        self.assertEqual([p.amount for p in self.exchange.submitted], [10])
        self.assertEqual(self.store.active_orders(KEY)[0]["requested_cash"], 10)
        self.assertEqual(self.store.optimized_capital()["available"], 190)
        self.assertEqual(self.manager.available_cash(), 90)

    def test_lower_setting_preserves_existing_reservation_and_blocks_reuse(self):
        self.turn_on()
        self.manager.tick()
        self.manager.update_settings({"strategies": {KEY: settings(3.25, 11)}})
        capital = self.store.optimized_capital()
        self.assertEqual((capital["committed"], capital["max_order"], capital["available"]), (10, 3.25, 1))
        market = replace(self.market, round_id="new-round")
        with self.assertRaisesRegex(ValueError, "额度不足"):
            self.store.prepare_order("other", KEY, market, "up", "Up", "BUY", .5, cash=3.25)
        self.assertEqual(len(self.store.active_orders(KEY)), 1)

    def test_recheck_after_save_and_db_version_guard(self):
        version = self.turn_on()["settings"]["revision"]
        self.exchange.prepare_callback = lambda: self.manager.update_settings({"strategies": {KEY: settings(3.25)}})
        self.manager.tick()
        self.assertFalse(self.exchange.submitted)
        self.assertFalse(self.store.active_orders())
        with self.assertRaisesRegex(ValueError, "设置已变化"):
            self.store.prepare_order("stale", KEY, self.market, "up", "Up", "BUY", .5, cash=3, settings_revision=version)
        with self.assertRaisesRegex(ValueError, "额度不足"):
            self.store.prepare_order("oversize", KEY, self.market, "up", "Up", "BUY", .5, cash=3.250001)
        self.exchange.prepare_callback = None
        self.manager._retry_after.clear()
        self.manager.tick()
        self.assertEqual([p.amount for p in self.exchange.submitted], [3.25])

    def test_saved_limit_never_overrides_cash_allowance_or_loss(self):
        self.turn_on()
        for key in ("balance", "allowance"):
            with self.subTest(key=key):
                old = self.manager.wallet[key]
                self.manager.wallet[key] = 9
                self.manager.tick()
                self.assertFalse(self.exchange.prepared)
                self.manager.wallet[key] = old
        self.store.daily_pnl = Mock(return_value=-10.01)
        self.manager.tick()
        self.assertFalse(self.exchange.prepared)
        self.assertFalse(self.store.active_orders())

    def test_invalid_config_rejected_atomically(self):
        original = self.store.config()
        for update in (settings(11, 10), settings(21, 50), settings(principal=0), settings(principal=True),
                       settings(principal=float("inf")), settings(stake=float("nan"))):
            with self.subTest(update=update), self.assertRaises(ValueError):
                self.store.update_config({"enabled": True, "strategies": {KEY: update}})
            self.assertEqual(self.store.config(), original)
        with self.assertRaises(ValueError):
            self.store.update_config({"strategies": {"MAIN": {"principal_dollars": 10}}})
        self.assertEqual(self.store.config(), original)


class SharedPaperBudgetTests(TestCase):
    make_engine = paper.PaperExecutionTests.make_engine
    frame = paper.PaperExecutionTests.frame
    book = paper.PaperExecutionTests.book
    advance = paper.PaperExecutionTests.advance

    def setUp(self):
        paper.PaperExecutionTests.setUp(self)
        self.live = ManagedLiveStore(self.root / "live.sqlite3")
        self.addCleanup(self.live.conn.close)
        self.engine = self.make_engine(KEY)
        self.engine.config_reader = self.live.config
        self.engine.signals.evaluate = Mock(return_value=(self.signal, .5))

    def test_same_rule_separate_balances_and_fees(self):
        self.live.update_config({"strategies": {KEY: settings(10, 15)}})
        original = self.live.optimized_capital()
        self.engine.decide()
        snapshot = self.engine.snapshot()
        self.assertEqual(snapshot["rules"], self.live.config()["strategies"][KEY])
        self.assertEqual((snapshot["capital"]["max_order"], snapshot["capital"]["spendable"]), (10, 5))
        self.assertEqual(self.store.reserved_cash(), 10)
        self.assertEqual(self.store.account()["cash_balance"], 90)
        self.advance(1.1)
        self.advance(9)
        stake = self.store.open_trades()[0]["stake"]
        self.assertGreater(stake, 5)
        self.assertLessEqual(stake, 10)
        self.assertEqual(self.live.optimized_capital(), original)
        other = replace(self.market, round_id="other")
        self.assertIn("本金", self.engine._entry_block(other, "Up", self.engine.snapshot()["rules"]))
        before = self.store.account()
        self.live.update_config({"strategies": {KEY: settings(3.75, 200)}})
        self.assertEqual(self.store.account(), before)
        self.assertIsNone(self.engine._entry_block(other, "Up", self.engine.snapshot()["rules"]))
        self.assertEqual(self.engine.snapshot()["capital"]["spendable"], before["cash_balance"])

    def test_save_during_final_paper_check_does_not_reserve_old_amount(self):
        self.live.update_config({"strategies": {KEY: settings()}})

        def recheck(*args):
            self.live.update_config({"strategies": {KEY: settings(4)}})
            return self.signal, .5, 1

        self.engine._entry_recheck = recheck
        self.engine.decide()
        self.assertIn("设置已变化", self.engine.last_event["message"])
        self.assertFalse(self.engine.pending())
        self.assertEqual(self.store.account()["cash_balance"], 100)
        self.assertEqual(self.live.optimized_capital()["max_order"], 4)
