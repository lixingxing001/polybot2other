import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from polybot2other.bot import PaperTradingBot
from polybot2other.config import Settings
from polybot2other.crossing_paper_bot import CrossingPaperBot
from polybot2other.experiments import (CROSSING_CONTROL_ID, CROSSING_PAPER_ID, CROSSING_PAPER_NAME,
                                      selected_strategy_variants)
from polybot2other.managed_live_store import ManagedLiveStore
from polybot2other.models import MarketRound
from polybot2other.optimized_main import StrictTwapMarketClient
from polybot2other.storage import TradeStore


class CrossingRegistrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.settings = Settings(
            db_path=root / "main.sqlite3", strategy_experiments_db_dir=root / "strategies",
            managed_live_dir=root / "live", btc_runtime_settings_path=root / "btc.json",
            strategy_experiments_enabled=True,
            strategy_experiments_variants=f"MAIN_OPTIMIZED,{CROSSING_PAPER_ID},{CROSSING_CONTROL_ID}",
            managed_live_enabled=True, paper_realistic_execution=True, live_trading_runtime_enabled=False,
            market_scout_enabled=False, llm_super_agent_enabled=False, initial_balance=230, stake_dollars=21,
            max_daily_loss=41, max_open_trades=3,
        )
        self.main = TradeStore(self.settings.db_path, self.settings.initial_balance)
        self.live = ManagedLiveStore(root / "live.sqlite3")
        self.addCleanup(self.main.conn.close)
        self.addCleanup(self.live.conn.close)
        self.before = self.live.config()
        self.manager = SimpleNamespace(store=self.live, market_input_snapshot=Mock(), exchange=Mock(),
                                       feed=SimpleNamespace(references=SimpleNamespace(snapshot=lambda: {}), polymarket=Mock()))
        self.parent = self.build_parent()
        self.bot = self.parent.strategy_experiments._bots[CROSSING_PAPER_ID]

    def build_parent(self):
        with patch("polybot2other.managed_live.ManagedLiveAccounts", return_value=self.manager):
            parent = PaperTradingBot(self.settings, self.main)
        for bot in parent.strategy_experiments._bots.values():
            self.addCleanup(bot.store.conn.close)
            self.addCleanup(bot.reference_feed.cache.conn.close)
        return parent

    def test_opt_in_isolation_rules_and_public_snapshots(self):
        self.assertNotIn(CROSSING_PAPER_ID, [v.variant_id for v in selected_strategy_variants("")])
        selected = selected_strategy_variants("main-optimized-crossing," + CROSSING_PAPER_ID)
        self.assertEqual([v.variant_id for v in selected], [CROSSING_PAPER_ID])
        self.assertIsInstance(self.bot, CrossingPaperBot)
        self.assertTrue(self.bot._ready())
        self.assertEqual(self.bot.store.db_path, self.settings.strategy_experiments_db_dir / "main_optimized_crossing.sqlite3")
        self.assertEqual(self.bot.store.account()["cash_balance"], 100)
        self.assertEqual(self.main.account()["cash_balance"], 230)
        self.assertIsNone(self.bot.managed_live)
        self.assertIsNone(self.bot.live_trading)
        self.assertIs(self.bot.references, self.manager.feed.references)
        self.assertNotIn(CROSSING_PAPER_ID, self.live.config()["strategies"])
        self.assertEqual(self.live.config(), self.before)

        account = self.bot.paper_execution.snapshot()
        rules = account["rules"]
        self.assertEqual((rules["stake_dollars"], rules["max_open_trades"], rules["max_daily_loss"]), (5, 1, 8))
        self.assertEqual(account["name"], CROSSING_PAPER_NAME)
        self.assertEqual(account["crossing"]["filled"]["settled"], 0)
        self.assertIsNot(self.parent.strategy_experiments._bots["MAIN_OPTIMIZED"].store, self.bot.store)
        variants = self.parent.strategy_experiments_snapshot()["variants"]
        summary = next(v for v in variants if v["variant_id"] == CROSSING_PAPER_ID)
        detail = self.parent.strategy_experiment_detail(CROSSING_PAPER_ID)["variant"]
        runtime = self.parent.paper_execution_service.snapshot()["accounts"]
        light = next(a for a in runtime if a["strategy_id"] == CROSSING_PAPER_ID)
        self.assertEqual(summary["paper_execution"]["crossing"], account["crossing"])
        self.assertEqual(detail["paper_execution"]["crossing"], account["crossing"])
        self.assertEqual(light["crossing"], account["crossing"])
        self.manager.exchange.submit.assert_not_called()

    def test_control_has_own_paper_ledger_and_never_inherits_live_limits(self):
        self.assertNotIn(CROSSING_CONTROL_ID, [v.variant_id for v in selected_strategy_variants("")])
        control = self.parent.strategy_experiments._bots[CROSSING_CONTROL_ID]
        self.assertTrue(control._ready())
        self.assertIs(control.references, self.bot.references)
        self.assertNotEqual(control.store.db_path, self.bot.store.db_path)
        self.assertIsNone(control.managed_live)
        self.assertIsNone(control.live_trading)
        self.assertNotIn(CROSSING_CONTROL_ID, self.live.config()["strategies"])
        self.assertEqual(self.live.config(), self.before)
        detail = self.parent.strategy_experiment_detail(CROSSING_CONTROL_ID)["variant"]
        self.assertIn("$20", detail["combo"])
        self.assertEqual(detail["metrics"]["cash_balance"], 100)
        snapshot = detail["paper_execution"]
        self.assertEqual(snapshot["strategy_id"], CROSSING_CONTROL_ID)
        self.assertEqual(snapshot["crossing"]["loss_remaining"], 20)
        original = self.bot.paper_execution.snapshot()
        self.assertEqual(original["crossing"]["loss_remaining"], 8)
        self.assertEqual(snapshot["rules"], {**original["rules"], "max_daily_loss": 20})
        with patch.object(control, "paper_execution", self.bot.paper_execution):
            self.assertFalse(control._ready())
        self.manager.exchange.submit.assert_not_called()

    def test_missing_or_wrong_engine_and_missing_market_inputs_disable_legacy_worker(self):
        other = self.parent.strategy_experiments._bots["MAIN_OPTIMIZED"].paper_execution
        with patch.object(self.bot, "_start_workers") as start_workers, patch.object(self.bot, "evaluate") as legacy:
            engine = self.bot.paper_execution
            for wrong in (None, other):
                with self.subTest(wrong=type(wrong).__name__):
                    self.bot.paper_execution = wrong
                    self.bot.start()
                    self.bot.optimized_tick()
            self.bot.paper_execution = engine
            with patch.object(self.bot, "_shared_market_provider", None):
                self.bot.start()
                self.bot.optimized_tick()
        start_workers.assert_not_called()
        legacy.assert_not_called()
        self.assertEqual(self.bot.store.open_trades(), [])

    def test_filtered_v2_observation_settles_by_token_identity_once_after_restart(self):
        now = time.time()
        start = (int(now)//300 - 2) * 300
        up, down = str(2**245 + 1), str(2**245 + 2)
        market = MarketRound(f"btc-updown-5m-{start}", "BTC", start, start+300, 100,
                             condition_id="0xab", up_token=up, down_token=down)
        self.bot.paper_execution._observe(market, {"side": "Down", "decision_at": start+100, "allowed": False})
        with self.assertRaisesRegex(ValueError, "市场身份已变化"):
            self.bot.store.upsert_round(replace(market, down_token=up))
        self.assertEqual(self.bot.store.get_round(market.round_id)["down_token"], down)
        client = StrictTwapMarketClient(self.bot.settings, self.bot.references)
        raw = {"slug": market.round_id, "version": "v2", "closed": True, "resolutionStatus": "resolved",
               "conditionId": "0xab", "outcomes": ["Down", "Up"], "outcomePrices": ["1", "0"],
               "positionIds": [int(down), up]}
        event = {"slug": market.round_id, "resolutionSource": "https://data.chain.link/streams/btc-usd-twap-60s-streams",
                 "markets": [{**raw, "conditionId": "0xother"}]}
        self.bot.polymarket = client
        with patch.object(client, "_get_event_by_slug", return_value=event):
            self.bot.settlements._poll(now, self.bot._official_result)
        self.assertIsNone(self.bot.store.get_round(market.round_id)["outcome"])
        resumed = self.build_parent().strategy_experiments._bots[CROSSING_PAPER_ID]
        resumed.polymarket = client
        event["markets"] = [raw]
        with patch.object(client, "_get_event_by_slug", return_value=event) as lookup:
            resumed.settlements._poll(now+1, resumed._official_result)
            lookup.assert_not_called()
            resumed.settlements._poll(now+16, resumed._official_result)
            resumed.settlements._poll(now+32, resumed._official_result)
        lookup.assert_called_once_with(market.round_id)
        self.assertIsNone(resumed.settlements.last_error)
        self.assertEqual(resumed.store.get_round(market.round_id)["settlement_source"], "polymarket_official")
        results = resumed.paper_execution.snapshot()["crossing"]
        self.assertEqual((results["filtered"]["settled"], results["filtered"]["correct"]), (1, 1))
        self.assertEqual(results["filled"]["markets"], 0)
        self.assertEqual(resumed.store.account()["cash_balance"], 100)
