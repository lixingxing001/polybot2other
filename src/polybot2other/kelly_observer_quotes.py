"""Read-only, prewarmed market inputs for the Kelly signal observer."""
import threading
import time

import httpx

from .managed_live_book import fresh_book


def quote_issue(exc):
    if isinstance(exc, httpx.HTTPStatusError):
        return f"公开行情接口返回 HTTP {exc.response.status_code}"
    if isinstance(exc, (httpx.TransportError, OSError)):
        return "公开行情连接失败"
    if str(exc) == "Public market metadata refresh is unavailable":
        return "官方市场交易规则暂不可读"
    if isinstance(exc, ValueError) and str(exc).startswith(("模拟盘口", "模拟交易需要")):
        return str(exc)
    return "官方市场或盘口数据无法验证"


class ObserverQuotes:
    def __init__(self, exchange, feed, pool, clock=time.time):
        self.exchange, self.feed, self.pool, self.clock = exchange, feed, pool, clock
        self.warming = None
        self.warm_round = None
        self.next_warm = 0.
        self.lock = threading.Lock()
        self.terms = None

    @staticmethod
    def identity(market):
        return market.round_id, market.condition_id, market.up_token, market.down_token

    def refresh_terms(self, market):
        started = self.clock()
        try:
            info = self.exchange.market_info(market, force=True)
        except (ValueError, OSError, httpx.HTTPError):
            with self.lock:
                self.terms = None
            return
        with self.lock:
            self.terms = self.identity(market), started, info

    def current_terms(self, market):
        with self.lock:
            if self.terms:
                key, started, info = self.terms
                if key == self.identity(market) and 0 <= self.clock() - started < 5:
                    return info
        return None

    def maintain(self):
        market = self.feed.current()
        now = self.clock()
        if not market or not market.started_at <= now < market.ends_at:
            return
        if self.warming is not None and not self.warming.done():
            return
        if self.warm_round == market.round_id and now < self.next_warm:
            return
        self.warm_round, self.next_warm = market.round_id, now + 4
        # PublicExchange validates both token IDs and expires metadata after 5s.
        self.warming = self.pool.submit(self.refresh_terms, market)

    def cached_book(self, market, side, token):
        now = self.clock()
        with self.feed.lock:
            current = self.feed.market
            if (not current or not current.started_at <= now < current.ends_at
                    or self.identity(current) != self.identity(market)):
                return None
            book = self.feed.quotes.get(side, {})
            rule = self.feed.rules.get(side, {})
            # WS frames carry depth, but minimum size and tick come from the official book.
            if (rule.get("token_id") != token or not 0 <= now - self.feed.rules_checked_at <= 45
                    or book.get("condition_id", market.condition_id) != market.condition_id
                    or not fresh_book(book, token, now, source_age=1000, receive_age=500)
                    or ("tick_size" in book and book["tick_size"] != rule["tick_size"])
                    or ("min_order_size" in book and book["min_order_size"] != rule["min_order_size"])):
                return None
            return {**rule, **book, "condition_id": market.condition_id}

    def entry(self, market, side, token):
        if (side, token) not in (("Up", market.up_token), ("Down", market.down_token)):
            raise ValueError("模拟盘口代币与信号方向不匹配")
        book = self.cached_book(market, side, token)
        pending = None if book else self.pool.submit(self.exchange.rest_book, token)
        try:
            info = self.current_terms(market) or self.exchange.market_info(market)
            if pending is not None:
                book = pending.result()
        finally:
            if pending is not None:
                pending.cancel()
        # Always take the most recent verified observation available, regardless of price.
        latest = self.cached_book(market, side, token)
        if latest and latest["received_ms"] > book["received_ms"] and latest["source_ms"] >= book["source_ms"]:
            book = latest
        return info, book

    def rest_book(self, token):
        # A separate request started AFTER simulated arrival establishes execution depth.
        return self.exchange.rest_book(token)

    def status(self):
        market = self.feed.current()
        sides = []
        if market:
            sides = [side for side, token in (("Up", market.up_token), ("Down", market.down_token))
                     if self.cached_book(market, side, token)]
        return {"round_id": market.round_id if market else None, "fresh_sides": sides,
                "terms_ready": bool(market and self.current_terms(market))}
