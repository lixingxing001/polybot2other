"""Run the BTC five-minute TWAP paper account independently of the dashboard."""

from __future__ import annotations

import argparse
import fcntl
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .split_feed import clock_ms
from .split_ledger import BOOK_CLOCK_LEAD_MS, book_time_valid
from .split_paper import FEED_ERRORS, message, publish
from .split_settings import read_paper_limit
from .tail_market import units
from .twap_lead import LeadFeed, LeadLedger, STRATEGY
from .twap_ledger import MODEL_AGE_MS, SIDES


class TwapWorker:
    def __init__(self, ledger, feed, *, settings_path=None):
        self.ledger = ledger
        self.feed = feed
        self.settings_path = settings_path
        self.current = None
        self.rate = None
        self.refresh_at = 0
        self.resolver = ThreadPoolExecutor(max_workers=1)
        self.pending_resolution = None
        self.next_check = {}

    def close(self):
        self.resolver.shutdown(wait=True, cancel_futures=True)

    def settlements(self, now, errors):
        if self.pending_resolution:
            market, job = self.pending_resolution
            if not job.done():
                return
            self.pending_resolution = None
            try:
                winner = job.result()
                if winner is not None:
                    self.ledger.settle(market, winner, now)
            except FEED_ERRORS as exc:
                errors.append(f"{market['slug']} 结算 · {message(exc)}")
        overdue = {m["slug"]: m for m in self.ledger.unresolved(now)}
        self.next_check = {s: at for s, at in self.next_check.items() if s in overdue}
        if overdue:
            slug = min(overdue, key=lambda s: (self.next_check.get(s, 0), overdue[s]["end"]))
            if self.next_check.get(slug, 0) <= now:
                self.next_check[slug] = now + 20_000
                market = overdue[slug]
                self.pending_resolution = market, self.resolver.submit(self.feed.resolve, market)

    def step(self):
        now = clock_ms()
        errors = []
        self.settlements(now, errors)
        start = now // 300_000 * 300
        if not self.current or self.current["start"] != start or now >= self.refresh_at:
            self.current = None
            try:
                self.current, self.rate = self.feed.market(start)
                self.refresh_at = now + 30_000
            except FEED_ERRORS as exc:
                errors.append("合约 · " + message(exc))
        market = self.current
        books, model, quotes = {}, {}, {}
        if market:
            try:
                books = self.feed.books(market, self.rate)
                confirm_at = max((book["source_ms"] for book in books.values()
                                  if 0 < book["source_ms"] - book["received_ms"] <= BOOK_CLOCK_LEAD_MS),
                                 default=0)
                delay = confirm_at - clock_ms()
                if 0 < delay <= BOOK_CLOCK_LEAD_MS:
                    time.sleep(delay / 1000)
            except FEED_ERRORS as exc:
                errors.append("盘口 · " + message(exc))
            try:
                model = self.feed.model(market, clock_ms())
            except FEED_ERRORS as exc:
                model = {"reason": "参考行情 · " + message(exc)}
        if self.settings_path is not None:
            try:
                self.ledger.round_cap = units(read_paper_limit(self.settings_path))
            except (OSError, ValueError, ArithmeticError) as exc:
                self.ledger.round_cap = None
                errors.append(f"无法读取开仓额度，暂停新开仓 · {message(exc)}")
        now = clock_ms()
        if now // 300_000 * 300 != start:
            market, books, model = None, {}, {}
        if market:
            self.ledger.observe(market, books, model, now)
            for side in SIDES:
                book = books.get(market[side.lower()])
                if book and book_time_valid(book, now):
                    quotes[side] = {
                        "bid": book["bids"][0][0] if book["bids"] else None,
                        "ask": book["asks"][0][0] if book["asks"] else None,
                        "fee_rate": self.rate, "source_ms": book["source_ms"], "received_ms": book["received_ms"],
                    }
        health = {
            "heartbeat_ms": now, "market_ok": market is not None,
            "model_ok": model.get("p_up") is not None and 0 <= now - model["as_of_ms"] <= MODEL_AGE_MS,
            "books_ok": len(quotes) == 2 and all(q["ask"] and q["bid"] for q in quotes.values()),
            "errors": errors,
        }
        return {**self.ledger.snapshot(now), "strategy_id": STRATEGY, "mode": "PAPER_ONLY",
                "as_of": now // 1000, "market": market or {}, "quotes": quotes, "model": model,
                "health": health}


def main():
    parser = argparse.ArgumentParser(description="BTC 五分钟 TWAP 候选 L1 前向模拟盘")
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--status-file", type=Path, required=True)
    parser.add_argument("--lead", action="store_true", required=True, help="运行候选 L1 的独立模拟账户")
    args = parser.parse_args()
    args.data_dir.mkdir(exist_ok=True, parents=True)
    args.status_file.parent.mkdir(exist_ok=True, parents=True)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    with (args.data_dir / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ledger = LeadLedger(args.data_dir / "twap-lead.sqlite3")
        feed = LeadFeed()
        worker = TwapWorker(ledger, feed, settings_path=args.status_file.parent / "settings.json")
        try:
            while not stop.is_set():
                tick = time.monotonic()
                publish(args.status_file, worker.step())
                stop.wait(max(0.1, 3 - (time.monotonic() - tick)))
        finally:
            feed.seconds.close()
            worker.close()
            ledger.close()


if __name__ == "__main__":
    main()
