"""BTC 概率校准候选。临时账本、确定性时间、内存行情，无外部钱包操作。"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from polybot2other.bot import PaperTradingBot
from polybot2other.btc_calibration import MIN_TRAIN, calibrated_probability, is_validation
from polybot2other.config import Settings
from polybot2other.experiments import CALIBRATED_PAPER_ID as ID, selected_strategy_variants
from polybot2other.managed_live_store import ManagedLiveStore
from polybot2other.models import MarketRound, Signal
from polybot2other.optimized_reference import ReferenceCache, SPOT, TWAP
from polybot2other.shared_market_inputs import MarketInputs
from polybot2other.storage import TradeStore


class CalibratedPaperTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.start = 1800000000
        self.now = self.start + 100.
        clock = patch("time.time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.settings = Settings(
            db_path=root/"main.sqlite3", strategy_experiments_db_dir=root/"strategies",
            managed_live_dir=root/"live", btc_runtime_settings_path=root/"btc.json",
            strategy_experiments_enabled=True, strategy_experiments_variants=ID,
            managed_live_enabled=True, paper_realistic_execution=True, live_trading_runtime_enabled=False,
            market_scout_enabled=False, llm_super_agent_enabled=False,
            initial_balance=330., stake_dollars=26., max_open_trades=8, max_daily_loss=51.)
        self.main = TradeStore(self.settings.db_path, 330)
        self.live = ManagedLiveStore(root/"live.sqlite3")
        self.original = self.live.config()
        self.refs = ReferenceCache(root/"reference.sqlite3")
        for db in (self.main, self.live, self.refs):
            self.addCleanup(db.conn.close)
        self.market = MarketRound(f"btc-updown-5m-{self.start}", "BTC", self.start, self.start+300, 100.,
                                  condition_id="condition", up_token="up", down_token="down")
        self.info = dict(fee_rate=.05, fee_exponent=1, tick_size="0.01", neg_risk=False)
        self.price = .62
        self.depth = 1000
        self.exchange = Mock()
        self.exchange.paper_market_info.return_value = self.info
        self.exchange.paper_rest_book.side_effect = lambda token, *_: self.book(token)
        self.manager = SimpleNamespace(store=self.live, market_input_snapshot=self.frame, exchange=self.exchange,
                                       feed=SimpleNamespace(references=self.refs, polymarket=Mock()))
        self.boot()
        with self.refs.conn:
            for age in range(121, 0, -1):
                stamp = (self.now-age)*1000
                self.refs.conn.execute("INSERT INTO reference_ticks VALUES(?,?,?,?,?,0)",
                                       (SPOT, stamp, 100.16, "100.16", stamp+100))

    def boot(self):
        with patch("polybot2other.managed_live.ManagedLiveAccounts", return_value=self.manager):
            self.parent = PaperTradingBot(self.settings, self.main)
        self.bot = self.parent.strategy_experiments._bots[ID]
        self.store = self.bot.store
        self.addCleanup(self.store.conn.close)
        self.addCleanup(self.bot.reference_feed.cache.conn.close)
        self.engine = self.bot.paper_execution
        if self.engine:
            self.engine.clock = lambda: self.now
            self.rule = self.engine.config_reader()["strategies"][ID]

    def book(self, token):
        ask = self.price if token == "up" else round(1.01-self.price, 2)
        return dict(token_id=token, best_ask=ask, best_bid=ask-.01, ask_size=self.depth, bid_size=1000,
                    source_ms=self.now*1000, received_ms=self.now*1000, tick_size="0.01", min_order_size=5,
                    asks=[dict(price=ask, size=self.depth)], bids=[dict(price=ask-.01, size=1000)])

    def frame(self):
        source = (self.now-1)*1000
        ref = {"ready": True, "protocol_verified": True, "latest": {
            SPOT: dict(price=100.16, source_ms=source, received_ms=source+100),
            TWAP: dict(price=100.10, source_ms=source, received_ms=source+100)}}
        return MarketInputs(self.market, ref, {}, {"Up": self.book("up"), "Down": self.book("down")},
                            self.now, "test-frame", None)

    def historical(self, index, validation=False, outcome="Up", source="polymarket_official", late=False):
        # 每个分组都使用预先固定的市场身份，无重复市场。
        start = self.start - (index+1)*300
        slug = f"btc-updown-5m-{start}"
        if is_validation(slug) != validation:
            return False
        m = replace(self.market, round_id=slug, started_at=start, ends_at=start+300)
        self.store.upsert_round(m)
        frame = replace(self.frame(), market=m, observed_at=start+100)
        frame.quotes["Up"].update(source_ms=(start+100)*1000, received_ms=(start+100)*1000)
        self.engine.study.first_signal(frame,
                                      Signal("BTC", "Up", .89, .62, 16, "fixture"), .63, .01)
        self.store.settle_round_outcome(slug, outcome, self.now+60 if late else start+310, settlement_source=source)
        return True

    def train(self, n=MIN_TRAIN, outcome="Up"):
        count = 0
        for i in range(240, 10, -1):
            if self.historical(i, outcome=outcome):
                count += 1
                if count == n:
                    return
        self.fail("训练夹具不足")

    def stats(self):
        return self.engine.snapshot()["calibration"]

    def test_idle_equity_is_bounded_and_balance_changes_still_recorded(self):
        self.store.record_equity()
        before = self.store.conn.execute("SELECT count(*) FROM equity_curve").fetchone()[0]
        for _ in range(20):
            self.store.record_equity()
        self.assertEqual(self.store.conn.execute("SELECT count(*) FROM equity_curve").fetchone()[0], before)
        self.train()
        self.engine.decide()
        self.store.record_equity()
        last = self.store.conn.execute("SELECT cash_balance FROM equity_curve ORDER BY id DESC LIMIT 1").fetchone()[0]
        self.assertEqual(last, 95)

    def test_isolated_runtime_and_missing_public_adapter(self):
        self.assertTrue(self.bot._ready())
        self.assertNotIn(ID, [v.variant_id for v in selected_strategy_variants("")])
        self.assertNotIn(ID, self.original["strategies"])
        self.assertIsNone(self.bot.managed_live)
        self.assertIsNone(self.bot.live_trading)
        self.assertIsNone(self.engine.book_reader)
        self.assertEqual(self.store.db_path, self.settings.strategy_experiments_db_dir / (ID.lower()+".sqlite3"))
        self.assertEqual(self.store.account()["cash_balance"], 100)
        self.assertEqual([self.rule[k] for k in ("stake_dollars", "max_open_trades", "max_daily_loss")], [5, 1, 8])
        self.engine.decide()
        self.assertEqual(self.stats()["observed"], 1, self.engine.last_event)
        self.assertEqual(self.parent.strategy_experiment_detail(ID)["variant"]["paper_execution"]["calibration"], self.stats())
        self.assertEqual(self.live.config(), self.original)
        self.assertEqual(self.main.account()["cash_balance"], 330)
        self.exchange.paper_rest_book = None
        self.boot()
        self.assertIsNone(self.engine)
        with patch.object(self.bot, "_start_workers") as workers, patch.object(self.bot, "evaluate") as fallback:
            self.bot.start()
            self.bot.optimized_tick()
        workers.assert_not_called()
        fallback.assert_not_called()
        self.exchange.submit.assert_not_called()
        self.exchange.market_info.assert_not_called()
        self.exchange.rest_book.assert_not_called()

    def test_training_uses_only_prior_official_labels_and_keeps_first_forecast(self):
        self.train(MIN_TRAIN-1)
        for i in range(10):
            if is_validation(f"btc-updown-5m-{self.start-(i+1)*300}"):
                self.historical(i, validation=True)
            else:
                self.historical(i, source="chainlink" if i % 2 else "polymarket_official", late=i % 2 == 0)
        self.engine.decide()
        before = self.stats()["latest"]
        self.assertEqual(before["training"], MIN_TRAIN-1)
        self.assertIsNone(before["probability"])
        self.assertEqual(self.stats()["validation"], 0)
        self.now += 61
        self.boot()
        self.engine.decide()
        self.assertEqual(self.stats()["latest"], before)
        self.assertEqual(self.store.paper_order_count(), 0)
        self.assertEqual(self.store.account()["cash_balance"], 100)

    def test_paired_brier_scores_include_validation_markets_without_fills(self):
        self.train()
        ids = [i for i in range(10) if is_validation(f"btc-updown-5m-{self.start-(i+1)*300}")]
        self.assertGreaterEqual(len(ids), 2)
        for i, outcome in zip(ids, ["Down", "Up"]):
            self.historical(i, True, outcome)
        result = self.stats()
        self.assertEqual((result["training"], result["validation"], result["validation_fills"]), (60, 2, 0))
        p = (60 + .89*20)/80
        for key, score in (("brier", p), ("base_brier", .89), ("market_brier", .615)):
            self.assertAlmostEqual(result[key], (score**2 + (1-score)**2)/2)
        self.assertEqual(result["hit_rate"], .5)
        self.assertAlmostEqual(result["mean_probability"], p)
        self.engine.decide()
        self.assertEqual(self.stats()["latest"]["training"], 60)
        self.assertEqual(self.stats()["latest"]["band_wins"], 60)
        self.assertEqual(self.stats()["validation"], 2)

    def test_downward_calibration_blocks_order_and_no_history_does_not_fall_back(self):
        self.assertIsNone(calibrated_probability(.9, 100, 0, 0))
        self.train(outcome="Down")
        self.engine.decide()
        self.assertLess(self.stats()["latest"]["probability"], .3)
        self.assertEqual(self.engine.pending(), [])
        self.exchange.paper_rest_book.assert_not_called()

    def test_fill_clv_before_confirmation_and_after_restart_and_official_settlement(self):
        self.train()
        self.engine.decide()
        order, = self.engine.pending()
        self.assertAlmostEqual(order["signal"]["confidence"], self.stats()["latest"]["probability"], places=6)
        self.assertEqual(self.store.account()["cash_balance"], 95)
        self.now += 1.2
        self.engine.poll()
        order, = self.engine.pending()
        self.assertEqual(order["phase"], "CONFIRMING")
        match = self.now
        price = order["fill"]["price"]
        self.now = match+10
        self.price = .65
        self.engine.decide()
        self.assertEqual(self.stats()["marks"][0]["samples"], 1)
        self.assertAlmostEqual(self.stats()["marks"][0]["clv"], .645-price)
        self.assertLess(self.stats()["marks"][0]["after_buy_fee"], .645-price)
        self.boot()
        self.now = match+12
        self.price = .52
        self.engine.poll()
        self.engine.poll()
        self.engine.decide()
        trade, = self.store.open_trades()
        self.assertAlmostEqual(self.store.account()["cash_balance"]+trade["stake"], 100)
        self.assertLessEqual(trade["stake"], 5.)
        self.assertAlmostEqual(self.stats()["marks"][0]["clv"], .645-price)
        self.now = match+30
        self.engine.decide()
        self.assertAlmostEqual(self.stats()["marks"][1]["clv"], .515-price)
        self.now = match+61
        stale = self.frame()
        stale.quotes["Up"]["source_ms"] = (match+59.9)*1000
        self.engine._record_mark(stale)
        self.engine._record_mark(replace(self.frame(), market=replace(self.market, round_id="other")))
        self.assertEqual(self.stats()["marks"][2]["samples"], 0)
        self.now = match+66
        self.engine.decide()
        self.assertEqual([v["samples"] for v in self.stats()["marks"]], [1, 1, 0])
        self.assertEqual(self.store.paper_order_count(), 1)
        self.now = self.market.ends_at + 10
        self.bot.polymarket.get_paper_position_resolution.return_value = {"outcome":"Up"}
        self.bot.forecast_settlements._poll(self.now, self.bot._official_result)
        self.bot.forecast_settlements._poll(self.now+16, self.bot._official_result)
        self.bot.polymarket.get_paper_position_resolution.assert_called_once()
        self.assertEqual(self.store.open_trades(), [])
        self.now += 61
        self.engine.poll()
        self.engine.poll()
        self.assertAlmostEqual(self.store.account()["cash_balance"], 100+trade["shares"]-trade["stake"], places=5)
        self.assertEqual(self.main.account()["cash_balance"], 330)
        self.assertEqual(self.live.config(), self.original)
        self.exchange.submit.assert_not_called()

    def test_failed_preflight_and_recheck_do_not_reserve(self):
        self.train()
        self.exchange.paper_rest_book.side_effect = ValueError("公开盘口暂不可用")
        self.engine.decide()
        self.assertEqual(self.engine.last_event["code"], "EXECUTION_WAIT")
        self.assertEqual(self.store.account()["cash_balance"], 100)
        self.now += 3.1
        self.exchange.paper_rest_book.side_effect = lambda token, *_: self.book(token)
        self.engine.frame_reader = lambda: replace(self.frame(), market=replace(self.market, up_token="another"))
        self.engine.decide()
        self.assertIn("市场已切换", self.engine.last_event["message"])
        self.assertEqual(self.store.paper_order_count(), 0)
        self.assertEqual(self.store.account()["cash_balance"], 100)

    def test_parallel_decisions_and_unfilled_restart_never_double_reserve(self):
        self.train()
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: self.engine.decide(), range(2)))
        self.assertEqual(self.store.paper_order_count(), 1)
        self.assertEqual(self.store.account()["cash_balance"], 95)
        self.boot()
        self.engine.decide()
        self.assertEqual(self.store.paper_order_count(), 1)
        self.assertEqual(self.store.account()["cash_balance"], 100)
        self.assertEqual(self.engine.pending(), [])

    def test_partial_fill_and_loss_limit(self):
        self.train()
        self.engine.decide()
        self.now += 1.1
        self.depth = 4
        self.engine.poll()
        self.now += 14
        self.engine.poll()
        self.assertEqual(self.engine.snapshot()["counts"]["PARTIAL"], 1)
        self.assertEqual(self.store.open_trades()[0]["shares"], 2)
        self.now = self.market.ends_at + 2
        self.store.settle_round_outcome(self.market.round_id, "Down", self.now, settlement_source="polymarket_official")
        self.assertAlmostEqual(self.store.account()["cash_balance"], 100 - 1.24 - .02356, places=5)
        other = replace(self.market, round_id="next")
        self.assertIn("亏损额度", self.engine._entry_block(other, "Down", {**self.rule, "max_daily_loss":6}))
        self.assertIsNone(self.engine._entry_block(other, "Down", self.rule))

    def test_resolved_observation_without_order_and_stale_inputs(self):
        bad = self.frame()
        bad.quotes["Up"]["received_ms"] -= 4000
        self.engine._evaluate(self.rule, bad, self.info)
        self.assertEqual(self.stats()["observed"], 0)
        self.engine.decide()
        self.now = self.market.ends_at+2
        self.bot.polymarket.get_paper_position_resolution.return_value = {"outcome":"Down"}
        self.bot.forecast_settlements._poll(self.now, self.bot._official_result)
        self.assertEqual(self.stats()["settled"], 1)
        self.assertEqual(self.stats()["validation"], 0)
        self.assertEqual(self.store.paper_order_count(), 0)
