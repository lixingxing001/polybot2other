"""只使用临时 SQLite 和确定性时钟，验证候选信号直至模拟成交和官方结算。"""
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from polybot2other.config import Settings
from polybot2other.crossing_policy import CrossingPaperExecution
from polybot2other.experiments import CROSSING_CONTROL_ID, CROSSING_PAPER_ID
from polybot2other.managed_live_client import ManagedExchange
from polybot2other.models import MarketRound
from polybot2other.optimized_reference import ReferenceCache, SPOT, TWAP
from polybot2other.paper_execution import ExecutionPolicy, PaperExecutionService, buy_terms
from polybot2other.shared_market_inputs import MarketInputs
from polybot2other.storage import TradeStore


class CrossingPaperExecutionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.now = 1800000100.
        clock = patch("time.time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.market = MarketRound("btc-updown-5m-1800000000", "BTC", 1800000000., 1800000300., 100.,
                                  condition_id="condition", up_token="up", down_token="down")
        self.store = TradeStore(root / "crossing.sqlite3", 100)
        self.refs = ReferenceCache(root / "reference.sqlite3")
        self.addCleanup(self.store.conn.close)
        self.addCleanup(self.refs.conn.close)
        settings = Settings(db_path=self.store.db_path, market_scout_enabled=False, llm_super_agent_enabled=False)
        self.bot = SimpleNamespace(settings=settings, store=self.store, _lock=threading.RLock(),
                                   paper_trading_paused=False, _sync_shared_market_inputs=self.frame)
        self.rule = dict(enabled=True, stake_dollars=5., max_open_trades=1, max_daily_loss=8.,
                         take_profit_pct=20., stop_loss_pct=40.)
        self.info = dict(fee_rate=.07, fee_exponent=1, tick_size="0.01", neg_risk=False)
        self.engine = self.make_engine()
        self.spot, self.twap = 100.16, 99.99
        self.history()

    def make_engine(self, strategy_id=CROSSING_PAPER_ID):
        return CrossingPaperExecution(self.bot, strategy_id, self.bot.settings, frame_reader=self.frame,
            info_reader=lambda *a, **kw: self.info, book_reader=self.book,
            config_reader=lambda: {"revision": 1, "strategies": {strategy_id: self.rule}},
            feed=SimpleNamespace(references=self.refs), policy=ExecutionPolicy(confirmation_seconds=10),
            clock=lambda: self.now)

    def history(self, *, slope=.001):
        with self.refs.conn:
            self.refs.conn.execute("DELETE FROM reference_ticks")
            for age in range(121, 0, -1):
                source = (self.now - age) * 1000
                price = self.spot - (age - 1) * slope
                self.refs.conn.execute("INSERT INTO reference_ticks VALUES(?,?,?,?,?,0)",
                                       (SPOT, source, price, str(price), source + 100))

    def book(self, token):
        return dict(token_id=token, best_ask=.62, best_bid=.61, ask_size=1000, bid_size=1000,
                    source_ms=self.now*1000, received_ms=self.now*1000, tick_size="0.01", min_order_size=5,
                    asks=[dict(price=.62, size=1000)], bids=[dict(price=.61, size=1000)])

    def frame(self, *, twap=None, twap_received=None):
        source = (self.now-1)*1000
        ref = {"ready": True, "protocol_verified": True, "latest": {
            SPOT: dict(price=self.spot, source_ms=source, received_ms=source+100),
            TWAP: dict(price=self.twap if twap is None else twap, source_ms=source,
                       received_ms=source+100 if twap_received is None else twap_received)}}
        return MarketInputs(self.market, ref, {}, {"Up": self.book("up"), "Down": self.book("down")},
                            self.now, "test-frame", None)

    def stages(self):
        return self.engine.snapshot()["crossing"]

    def test_signal_to_fill_uses_isolated_five_dollar_budget_then_rolling_loss(self):
        self.engine.decide()
        orders = self.engine.pending()
        self.assertEqual(len(orders), 1, self.engine.last_event)
        self.assertEqual(orders[0]["amount"], 5)
        self.assertEqual(orders[0]["crossing_decision"]["side"], "Up")
        self.assertGreater(orders[0]["crossing_decision"]["momentum_30_bps"], 0)
        self.assertEqual(self.store.account()["cash_balance"], 95)
        self.engine.decide()
        self.assertEqual(self.store.paper_order_count(), 1)
        self.now += 1.1
        self.engine.poll()
        self.now += 10
        self.engine.poll()
        trade, = self.store.open_trades()
        self.assertGreater(trade["stake"], 4.5)
        self.assertLessEqual(trade["stake"], 5)
        self.assertAlmostEqual(self.store.account()["cash_balance"] + trade["stake"], 100, places=6)
        second = replace(self.market, round_id="btc-updown-5m-1800000300")
        self.assertIn("持仓", self.engine._entry_block(second, "Down", self.rule))
        self.assertEqual(self.stages()["filled"]["pending"], 1)
        self.now = self.market.ends_at + 2
        self.store.settle_round_outcome(self.market.round_id, "Down", now=self.now)
        result = self.stages()
        self.assertEqual(result["filled"]["wrong"], 1)
        self.assertEqual(result["base"]["wrong"], 1)
        self.assertEqual(result["coverage"], 1)
        self.assertAlmostEqual(result["net_without_best_day"], -trade["stake"], places=6)
        self.assertIn("亏损额度", self.engine._entry_block(second, "Down", self.rule))
        self.assertTrue(result["budget_blocked"])
        self.assertAlmostEqual(result["loss_remaining"], 8-trade["stake"], places=6)
        self.assertEqual(result["budget_ready_at"], self.now+86401)
        self.now += 86401
        self.assertIsNone(self.engine._entry_block(second, "Down", self.rule))
        self.assertFalse(self.stages()["budget_blocked"])
        self.assertIsNone(self.stages()["budget_ready_at"])

    def test_isolated_control_reserves_once_per_market_and_caps_loss_after_four_fills(self):
        self.rule["max_daily_loss"] = 20
        self.engine = self.make_engine(CROSSING_CONTROL_ID)
        losses = []
        for n in range(4):
            start = 1800000000 + 300*n
            self.now = start+100.
            self.market = replace(self.market, round_id=f"btc-updown-5m-{start}", started_at=start, ends_at=start+300)
            self.history()
            self.engine.decide()
            self.engine.decide()
            order, = self.engine.pending()
            self.assertEqual(order["amount"], 5)
            self.assertEqual(order["crossing_decision"]["side"], "Up")
            self.assertAlmostEqual(self.stages()["loss_remaining"], 15-sum(losses), places=6)
            self.assertFalse(self.stages()["budget_blocked"])
            self.now += 1.1
            self.engine.poll()
            self.now += 10
            self.engine.poll()
            trade, = self.store.open_trades()
            self.assertTrue(4.5 < trade["stake"] <= 5)
            losses.append(trade["stake"])
            self.now = self.market.ends_at+2
            self.store.settle_round_outcome(self.market.round_id, "Down", now=self.now)
        self.engine = self.make_engine(CROSSING_CONTROL_ID)
        result = self.stages()
        self.assertTrue(result["budget_blocked"])
        self.assertEqual(result["budget_ready_at"], 1800000302+86401)
        self.assertEqual(result["filled"]["wrong"], 4)
        self.assertAlmostEqual(result["loss_remaining"], 20-sum(losses), places=6)
        self.assertAlmostEqual(self.store.account()["cash_balance"], 100-sum(losses), places=6)
        other = replace(self.market, round_id="btc-updown-5m-1800001200")
        self.assertIn("亏损额度", self.engine._entry_block(other, "Up", self.rule))
        self.now = result["budget_ready_at"]
        self.assertIsNone(self.engine._entry_block(other, "Up", self.rule))
        self.assertFalse(self.stages()["budget_blocked"])

    def test_recheck_equality_filters_and_keeps_first_observations_on_restart(self):
        self.engine.frame_reader = lambda: self.frame(twap=self.market.target_price)
        self.engine.decide()
        self.assertIn("复查", self.engine.last_event["message"])
        self.assertEqual(self.store.paper_order_count(), 0)
        self.assertEqual(self.store.account()["cash_balance"], 100)
        result = self.stages()
        self.assertEqual([result[k]["pending"] for k in ("base","passed","filtered","filled")], [1,1,1,0])
        self.engine = self.make_engine()
        self.spot, self.twap = 99.84, 99.80
        self.history(slope=-.001)
        self.engine.decide()
        stages = self.store.conn.execute("SELECT stage,side FROM crossing_observations").fetchall()
        self.assertEqual(dict(stages), {"base":"Up", "passed":"Up", "filtered":"Up"})
        self.store.settle_round_outcome(self.market.round_id, "Down", settlement_source="chainlink")
        self.assertEqual(self.stages()["filtered"]["pending"], 1)
        self.store.settle_round_outcome(self.market.round_id, "Up")
        self.assertEqual(self.stages()["filtered"]["correct"], 1)

    def test_filtered_only_market_preserves_official_identity_and_correct_direction(self):
        self.twap = self.market.target_price
        for _ in range(3):
            self.engine.decide()
        self.assertEqual(self.store.paper_order_count(), 0)
        self.assertEqual(self.store.get_round(self.market.round_id)["up_token"], "up")
        self.assertEqual(self.store.conn.execute("SELECT count(*) FROM crossing_observations").fetchone()[0], 2)
        self.store.settle_round_outcome(self.market.round_id, "Down")
        result = self.stages()
        self.assertEqual(result["filtered"]["wrong"], 1)
        self.assertEqual(result["passed"]["markets"], 0)
        self.assertEqual(result["coverage"], 0)
        self.assertIsNone(result["net_without_best_day"])

    def test_down_requires_negative_momentum_and_twap_above_target(self):
        self.spot, self.twap = 99.84, 100.01
        self.history(slope=.001)
        self.engine.decide()
        self.assertEqual(self.stages()["filtered"]["markets"], 1)
        self.assertEqual(self.store.paper_order_count(), 0)
        self.history(slope=-.001)
        self.engine.decide()
        order, = self.engine.pending()
        self.assertEqual(order["side"], "Down")
        self.assertLess(order["crossing_decision"]["momentum_30_bps"], 0)

    def test_late_history_and_future_twap_cannot_enter_or_inflate_base_count(self):
        with self.refs.conn:
            self.refs.conn.execute("UPDATE reference_ticks SET received_ms=? WHERE source_ms<?",
                                   ((self.now + 10)*1000, (self.now-45)*1000))
        self.engine.decide()
        self.assertEqual(self.stages()["base"]["markets"], 0)
        self.assertEqual(self.store.paper_order_count(), 0)
        self.history()
        self.bot._sync_shared_market_inputs = lambda: self.frame(twap_received=self.now*1000+1)
        self.engine.decide()
        self.assertEqual(self.stages()["base"]["markets"], 0)
        self.assertIn("等待已收到", self.engine.last_event["message"])

    def test_gap_in_momentum_window_is_filtered_with_no_order(self):
        with self.refs.conn:
            self.refs.conn.execute("DELETE FROM reference_ticks WHERE source_ms BETWEEN ? AND ?",
                                   ((self.now-19)*1000, (self.now-12)*1000))
        self.engine.decide()
        self.assertEqual(self.stages()["filtered"]["pending"], 1)
        self.assertIn("断档", self.engine.last_event["message"])
        self.assertEqual(self.store.paper_order_count(), 0)

    def test_simultaneous_reservations_only_debit_once(self):
        signal, limit = self.engine._evaluate(self.rule, self.frame(), self.info)
        terms = buy_terms(5, limit, self.info, self.book("up"))
        barrier = threading.Barrier(2)

        def send():
            barrier.wait(timeout=5)
            try:
                self.engine._queue(self.market, signal, "BUY", terms, 1, 1)
            except ValueError as exc:
                return str(exc)
            return "ok"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: send(), range(2)))
        self.assertCountEqual(results, ["ok", "已有模拟订单等待确认"])
        self.assertEqual(self.store.reserved_cash(), 5)
        self.assertEqual(self.store.account()["cash_balance"], 95)

    def test_service_uses_public_v2_and_skips_missing_public_adapter(self):
        root = self.store.db_path.parent
        main_store = TradeStore(root / "main.sqlite3", 1000)
        self.addCleanup(main_store.conn.close)
        settings = replace(self.bot.settings, stake_dollars=99, max_daily_loss=100, max_open_trades=4)
        main = SimpleNamespace(store=main_store, settings=settings,
            strategy_experiments=SimpleNamespace(_bots={CROSSING_PAPER_ID:self.bot}))
        self.bot.settings = replace(self.bot.settings, stake_dollars=5, max_open_trades=1, max_daily_loss=8)
        exchange = ManagedExchange(settings)
        self.addCleanup(exchange.http.close)
        live_config = Mock(side_effect=AssertionError("候选不得读取实盘配置"))
        manager = SimpleNamespace(store=SimpleNamespace(path=root/"live.db", config=live_config),
            exchange=exchange, market_input_snapshot=self.frame, feed=SimpleNamespace(references=self.refs))
        engine = PaperExecutionService(main, manager).engines[CROSSING_PAPER_ID]
        engine.clock = lambda: self.now
        rules = {"v":"v2", "c":"condition", "t":[{"t":"up","o":"Up"},{"t":"down","o":"Down"}],
                 "mts":.01, "mos":5, "fd":{"r":.07,"e":1,"to":True}}
        book = {**self.book("up"), "version":"v2", "market":"condition", "asset_id":"up",
                "neg_risk":False, "timestamp":self.now*1000}
        with patch.object(exchange.http, "get", side_effect=[Mock(json=lambda:rules), Mock(json=lambda:book)]), \
                patch.object(exchange,"client",side_effect=AssertionError("不应构造钱包客户端")):
            engine.decide()
        order, = engine.pending()
        self.assertEqual(order["amount"], 5)
        self.assertEqual(order["info"]["paper_protocol"], "v2")
        self.assertEqual(main_store.account()["cash_balance"], 1000)
        self.assertEqual(main_store.paper_order_count(), 0)
        self.assertEqual(self.store.account()["cash_balance"], 95)
        live_config.assert_not_called()
        manager.exchange = SimpleNamespace(market_info=Mock(), rest_book=Mock())
        self.assertNotIn(CROSSING_PAPER_ID, PaperExecutionService(main, manager).engines)
        self.assertIsNone(self.bot.paper_execution)
