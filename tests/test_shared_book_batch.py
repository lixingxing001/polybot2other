"""共享 BTC 盘口补读，只使用公开接口夹具和可控时钟。"""
from dataclasses import replace
import json
import threading
import unittest
from unittest.mock import Mock, patch

import httpx

from polybot2other.config import Settings
from polybot2other.managed_live_book import ReliableLiveBooks
from polybot2other.managed_live_client import ManagedExchange, PaperBookRulesChanged
from polybot2other.managed_live_signals import LiveMarketFeed
from polybot2other.models import MarketRound


class SharedBookBatchTests(unittest.TestCase):
    def setUp(self):
        self.now = 1800000100.
        for clock in ("time.time", "time.monotonic"):
            mock = patch(clock, side_effect=lambda: self.now)
            mock.start()
            self.addCleanup(mock.stop)
        self.market = MarketRound("r", "BTC", self.now-30, self.now+270, 100.,
                                  up_token="901", down_token="902", condition_id="condition")
        self.exchange = ManagedExchange(Settings())
        self.exchange.http.close()
        self.exchange.client = Mock(side_effect=AssertionError("不能调用钱包"))
        self.requests = []
        self.code = 200
        self.rows = [self.book("902"), self.book("901")]
        self.exchange.http = httpx.Client(transport=httpx.MockTransport(self.respond))
        self.addCleanup(self.exchange.http.close)
        self.stop = threading.Event()
        self.feed = object.__new__(LiveMarketFeed)
        self.feed._lock = threading.RLock()
        self.feed._stop = self.stop
        self.feed.current_market = self.market
        self.feed.paper_quotes = {}
        self.feed.latest_quotes = {}
        self.feed.execution_quotes = {}
        self.single = Mock(side_effect=lambda token, market: self.exchange._parse_book(
            self.book(token), token, display_only=False, received_at=self.now,
            allow_empty_sides=False, paper_rules=self.exchange._cached_book_rules(market)[1]))
        self.books = ReliableLiveBooks(self.feed._current_book_market, self.feed._publish_book_quotes,
                                       self.feed._book_quotes, None, market_book_reader=self.single,
                                       market_books_reader=self.exchange.paper_market_books)

    def book(self, token):
        return dict(asset_id=token, market="condition", timestamp=self.now*1000-120, version="v2",
                    bids=[{"price": ".40", "size": "15"}], asks=[{"price": ".41", "size": "20"}],
                    min_order_size="5", tick_size="0.01", neg_risk=False)

    def respond(self, request):
        self.requests.append((request.method, request.url.path))
        self.assertNotIn("Authorization", request.headers)
        if request.url.path == "/clob-markets/condition":
            return httpx.Response(200, json=dict(v="v2", c="condition", t=[{"t": "901", "o": "Up"},
                {"t": "902", "o": "Down"}], fd={"r": .07, "e": 1, "to": True}, mts="0.01", mos="5"))
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url.path, "/books")
        self.assertEqual(json.loads(request.content), [{"token_id": "901"}, {"token_id": "902"}])
        return httpx.Response(self.code, json=self.rows, headers={"Retry-After": "8"})

    def test_reordered_pair_retains_distinct_source_times_and_actual_receipt(self):
        self.rows[0]["timestamp"] -= 100
        books = self.exchange.paper_market_books(self.market)
        self.assertEqual(books["Down"]["source_ms"], self.now*1000-220)
        self.assertEqual(books["Up"]["source_ms"], self.now*1000-120)
        self.assertEqual(books["Up"]["received_ms"], self.now*1000)
        self.assertEqual(books["Down"]["token_id"], self.market.down_token)
        self.assertEqual(self.requests, [("GET", "/clob-markets/condition"), ("POST", "/books")])
        self.exchange.client.assert_not_called()

    def test_missing_duplicate_or_unknown_side_rejects_pair(self):
        a, b = self.rows
        for rows in ([a], [a, a], [a, {**b, "asset_id": "other"}], {"books": [a, b]}):
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, "方向不完整"):
                self.rows = rows
                self.exchange.paper_market_books(self.market)

    def test_wrong_market_or_rule_invalidates_cache_before_either_side_is_published(self):
        for field, value in (("market", "wrong"), ("version", "v1"), ("tick_size", "0.001")):
            with self.subTest(field=field), self.assertRaises(PaperBookRulesChanged):
                self.rows[1] = {**self.book("901"), field: value}
                self.exchange.paper_market_books(self.market)
            self.assertIsNone(self.exchange._paper_book_rules)

    def test_stale_side_does_not_keep_fresh_side_from_appearing(self):
        self.rows[0]["timestamp"] -= 4000
        self.books.repair_once(self.stop)
        self.assertEqual(set(self.feed.paper_quotes), {"Up"})
        self.assertEqual(self.feed.paper_quotes["Up"]["source"], "clob-rest-recovery")

    def test_fresh_quotes_skip_http_and_newer_ws_quote_wins_while_http_runs(self):
        self.books.repair_once(self.stop)
        self.assertEqual(len(self.requests), 2)
        self.books.repair_once(self.stop)
        self.assertEqual(len(self.requests), 2)
        self.now += .50
        def racing_read(market):
            pair = self.exchange.paper_market_books(market)
            ws = {**pair["Up"], "source": "clob-ws-live", "source_ms": self.now*1000-5}
            self.feed._publish_book_quotes(market, {"Up": ws})
            return pair
        self.books.market_books_reader = racing_read
        self.books.repair_once(self.stop)
        self.assertEqual(self.feed.paper_quotes["Up"]["source"], "clob-ws-live")
        self.assertEqual(self.feed.paper_quotes["Down"]["source_ms"], self.rows[0]["timestamp"])
        self.assertEqual(len(self.requests), 3)
        self.single.assert_not_called()

    def test_market_rollover_during_batch_never_publishes_old_depth(self):
        def switched(market):
            pair = self.exchange.paper_market_books(market)
            self.feed.current_market = replace(market, condition_id="new-condition")
            return pair
        self.books.market_books_reader = switched
        self.books.repair_once(self.stop)
        self.assertFalse(self.feed.paper_quotes)

    def test_rate_limit_pauses_all_http_and_recovers_after_retry_after(self):
        self.code = 429
        self.books.repair_once(self.stop)
        self.now += 7.9
        self.books.repair_once(self.stop)
        self.assertEqual(len(self.requests), 2)
        self.single.assert_not_called()
        self.code = 200
        self.now += .2
        self.rows = [self.book("901"), self.book("902")]
        self.books.repair_once(self.stop)
        self.assertEqual(set(self.feed.paper_quotes), {"Up", "Down"})
        self.assertEqual(self.books.stats["batch_successes"], 1)

    def test_batch_failure_uses_limited_single_recovery(self):
        self.code = 503
        self.books.repair_once(self.stop)
        self.books.repair_once(self.stop)
        self.assertEqual(self.single.call_count, 2)
        self.assertEqual(self.books.stats["batch_requests"], 1)
        self.assertEqual(set(self.feed.paper_quotes), {"Up", "Down"})

    def test_stream_retries_promptly_if_fallback_quotes_stop_updating(self):
        self.books.repair_once(self.stop)
        def advance(seconds):
            self.now += seconds
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.side_effect = advance
        started = self.now
        self.books._backlog_cooldown(self.market, stop)
        self.assertLessEqual(self.now-started, 2.)
        self.assertGreater(stop.wait.call_count, 0)
