"""Public-book refreshes shared by the five isolated MAIN-R1 Paper wallets."""
from concurrent.futures import ThreadPoolExecutor
import math
import time

from .trial_market_feed import TrialFeed


def fresh_empty_side(market, side, book, now):
    """Only a fresh, explicit official empty book can establish a market-wide veto."""
    if not isinstance(book, dict) or side not in ("Up", "Down"):
        return False
    token = market.up_token if side == "Up" else market.down_token
    return (book.get("source") == "r1-public-book" and book.get("token_id") == token
            and isinstance(book.get("bids"), list) and isinstance(book.get("asks"), list)
            and (not book["bids"] or not book["asks"])
            and all(type(book.get(key)) in (int, float) and math.isfinite(book[key])
                    and 0 <= now*1000-book[key] <= max_age
                    for key, max_age in (("source_ms", 3000), ("received_ms", 2500))))


class R1TrialFeed(TrialFeed):
    def __init__(self, source, exchange):
        super().__init__(source, exchange, strict_received_time=True,
                         market_book_reader=exchange.paper_market_book)
        self._public_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="r1-public-book")
        self._reading = set()
        self._last_read = {}

    def request_arrival_book(self, market, side, deadline, *, interval=.35):
        """Never block a matcher or delay another wallet's arrival deadline."""
        token = market.up_token if side == "Up" else market.down_token
        with self.lock:
            now = time.time()
            if (self.stop.is_set() or self.market != market or now >= deadline or token in self._reading
                    or now-self._last_read.get(token, 0) < interval):
                return
            self._last_read = {t: at for t, at in self._last_read.items() if now-at <= 2.}
            self._last_read[token] = now
            self._reading.add(token)
            self._public_pool.submit(self._refresh_side, market, side, token, deadline)

    def _refresh_side(self, market, side, token, deadline):
        try:
            # 只有本局、按原始接收时间验证的官方空深度，才算已观测的弃权。
            book = self.exchange.paper_market_book(token, market, allow_empty_sides=True)
            now = time.time()
            if (self.stop.is_set() or now > deadline or book["token_id"] != token
                    or not 0 <= now*1000-book["source_ms"] <= 3000
                    or not 0 <= now*1000-book["received_ms"] <= 2500):
                return
            book.update(source="r1-public-book", outcome=side,
                        bid_size=book["bids"][0]["size"] if book["bids"] else 0.,
                        ask_size=book["asks"][0]["size"] if book["asks"] else 0.)
            self.publish(market, {side: book})
        except Exception:
            # Transport failures are missing data. They cannot establish an empty side.
            return
        finally:
            with self.lock:
                self._reading.discard(token)

    def refresh_missing(self, frame, now):
        for side in ("Up", "Down"):
            book = frame.quotes.get(side, {})
            if frame.quote_error(side, now) and not fresh_empty_side(frame.market, side, book, now):
                self.request_arrival_book(frame.market, side, min(frame.market.ends_at, now+3), interval=2.)

    def close(self):
        with self.lock:
            self.stop.set()
        self._public_pool.shutdown(wait=True, cancel_futures=True)
        super().close()
