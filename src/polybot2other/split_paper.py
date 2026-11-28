"""Isolated Paper worker. Publishes a read-only snapshot for the existing dashboard."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError

from .split_direction import estimate
from .split_feed import SplitFeed, clock_ms
from .split_ledger import BOOK_AGE_MS, BOOK_CLOCK_LEAD_MS, SplitLedger, book_time_valid
from .split_settings import read_paper_limit

STRATEGY = "ARCSINE_SPLIT_PAPER_V2"
POLL_SECONDS = 3
FEED_ERRORS = (OSError, HTTPException, ValueError, KeyError, TypeError, ArithmeticError)


def message(exc):
    if isinstance(exc, HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, ValueError):
        return str(exc)[:120]
    return type(exc).__name__


def publish(path, data):
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    os.replace(temp, path)


class SplitWorker:
    def __init__(self, ledger, feed, *, started_ms=None, settings_path=None, reference_dir=Path("/market-source")):
        self.ledger = ledger
        self.feed = feed
        self.started_ms = clock_ms() if started_ms is None else started_ms
        self.settings_path = settings_path
        self.reference_dir = reference_dir
        self.catalog = {}
        self.source_health = {}
        self.next_settlement = {}
        self.scans = ThreadPoolExecutor(max_workers=4)

    def close(self):
        self.scans.shutdown(wait=True, cancel_futures=True)

    def scan_market(self, start, now_ms):
        cached = self.catalog.get(start)
        if not cached or now_ms - cached[0] >= 30_000:
            market, rate = self.feed.market(start)
            self.catalog[start] = now_ms, market, rate
        else:
            _, market, rate = cached
        errors, evidence = [], {}
        source_times = {}
        end = min(market["end"] - 1, clock_ms() // 1000)
        # Conservative restart: do not use a print from the second we started
        # or replay any fills potentially missed while the worker was offline.
        since = max(self.started_ms // 1000 + 1, market["start"] - 300, end - 30)
        if since <= end:
            try:
                evidence["tape"] = self.feed.trades(market, since, end)
                source_times["tape_ms"] = clock_ms()
            except FEED_ERRORS as exc:
                errors.append(f"盘口主动买入成交 · {message(exc)}")
        if market["start"] <= clock_ms() // 1000 < market["end"]:
            try:
                signal = estimate(self.reference_dir, market, clock_ms())
            except (*FEED_ERRORS, sqlite3.Error) as exc:
                signal = {"reason": f"BTC 参考行情暂不可用 · {message(exc)}"}
            evidence["direction"] = signal
            if signal.get("reference_ms"):
                source_times["reference_ms"] = signal["reference_ms"]
        try:
            books = self.feed.books(market, rate)
            source_times["books_ms"] = min(b["received_ms"] for b in books.values())
            # The public clock sometimes leads local receipt by a fraction of a second.
            # Wait in the scan thread, then let the ledger check the actual decision time.
            confirm_at = max(
                (b["source_ms"] for b in books.values()
                 if 0 < b["source_ms"] - b["received_ms"] <= BOOK_CLOCK_LEAD_MS),
                default=0,
            )
            delay_ms = confirm_at - clock_ms()
            if 0 < delay_ms <= BOOK_CLOCK_LEAD_MS:
                time.sleep(delay_ms / 1000)
        except FEED_ERRORS as exc:
            errors.append(f"盘口 · {message(exc)}")
            books = {}
        return market, books, evidence, source_times, errors

    def step(self):
        now_ms = clock_ms()
        now = now_ms // 1000
        errors = []
        if self.settings_path is not None:
            try:
                self.ledger.set_paper_limit(read_paper_limit(self.settings_path))
            except (OSError, ValueError, ArithmeticError) as exc:
                errors.append(f"模拟预算设置无效，沿用最近有效预算 · {message(exc)}")
        current = now // 300 * 300
        slots = (current, current + 300)
        self.catalog = {s: v for s, v in self.catalog.items() if s in slots}
        self.source_health = {s: v for s, v in self.source_health.items() if s in slots}
        jobs = {self.scans.submit(self.scan_market, slot, now_ms): ("market", slot) for slot in slots}
        pending = {m["slug"]: m for m in self.ledger.unsettled() if m["end"] <= now}
        self.next_settlement = {s: t for s, t in self.next_settlement.items() if s in pending}
        eligible = sorted((s for s in pending if self.next_settlement.get(s, 0) <= now),
                          key=lambda s: (self.next_settlement.get(s, 0), pending[s]["end"]))
        for slug in eligible[:2]:
            jobs[self.scans.submit(self.feed.resolve, pending[slug])] = "settle", slug
        for job in as_completed(jobs):
            kind, key = jobs[job]
            if kind == "settle":
                self.next_settlement[key] = now + 15
                try:
                    winner = job.result()
                except FEED_ERRORS as exc:
                    errors.append(f"{key} 结算 · {message(exc)}")
                    continue
                if winner is not None:
                    self.ledger.settle(key, winner, clock_ms())
                continue
            try:
                market, books, evidence, times, problems = job.result()
            except FEED_ERRORS as exc:
                errors.append(f"btc-updown-5m-{key} 市场 · {message(exc)}")
                continue
            self.ledger.process(market, books, evidence.get("tape"),
                                evidence.get("direction"), clock_ms())
            state = self.source_health.setdefault(key, {})
            state.update(times)
            if books:
                state["quotes"] = {
                    outcome: {"bid": b["bids"][0][0] if b["bids"] else None,
                              "ask": b["asks"][0][0] if b["asks"] else None,
                              "source_ms": b["source_ms"], "received_ms": b["received_ms"]}
                    for outcome in ("Up", "Down") if (b := books.get(market[outcome.lower()]))
                }
            errors.extend(f"{market['slug']} {problem}" for problem in problems)
        stamp = clock_ms()
        active_slot = stamp // 300_000 * 300
        state = self.source_health.get(active_slot, {})
        active_timestamps = (state.get(k, 0) for k in ("books_ms", "tape_ms"))
        quotes = state.get("quotes", {})
        quotes_fresh = len(quotes) == 2 and all(
            q["bid"] is not None and q["ask"] is not None
            and book_time_valid(q, stamp)
            for q in quotes.values()
        )
        health = {"ok": not errors and all(0 <= stamp - t <= 15_000 for t in active_timestamps),
                  "quotes_fresh": quotes_fresh, "quote_max_age_ms": BOOK_AGE_MS,
                  "poll_seconds": POLL_SECONDS, "market": f"btc-updown-5m-{active_slot}",
                  "heartbeat_ms": stamp, "errors": errors, **state}
        self.ledger.set_health(health)
        return self.snapshot(stamp, health)

    def snapshot(self, stamp, health):
        return {**self.ledger.snapshot(stamp), "as_of": stamp // 1000, "strategy_id": STRATEGY,
                "mode": "PAPER_ONLY", "health": health}


def main():
    parser = argparse.ArgumentParser(description="BTC 五分钟双边拆仓独立模拟盘")
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--status-file", type=Path, required=True)
    args = parser.parse_args()
    args.data_dir.mkdir(exist_ok=True, parents=True)
    args.status_file.parent.mkdir(exist_ok=True, parents=True)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    with (args.data_dir / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ledger = SplitLedger(args.data_dir / "split-paper.sqlite3")
        worker = SplitWorker(ledger, SplitFeed(), settings_path=args.status_file.parent / "settings.json")
        try:
            while not stop.is_set():
                tick = time.monotonic()
                publish(args.status_file, worker.step())
                stop.wait(max(0.1, POLL_SECONDS - (time.monotonic() - tick)))
        finally:
            worker.close()
            ledger.close()


if __name__ == "__main__":
    main()
