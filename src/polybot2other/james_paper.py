"""Run James's forward-only Paper accounts and publish a shared dashboard snapshot."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError

from .james_feed import PROFILE, WALLET, JamesFeed, clock_ms
from .james_ledger import JamesLedger

STRATEGY = "JAMES_EVENT_PAPER_V1"
POLL_MS = 3000
GAP_MS = 30_000
ERRORS = (OSError, HTTPException, ValueError, LookupError, TypeError, ArithmeticError)
LABELS = {"profile": "官方账户核对", "activity": "公开成交", "book": "市场盘口", "settle": "官方结算",
          "closed": "历史已平仓位", "stats": "历史账户统计"}


def problem(exc):
    if isinstance(exc, HTTPError):
        return f"HTTP {exc.code}"
    return str(exc)[:120] if isinstance(exc, ValueError) else type(exc).__name__


def timed(fn, *args):
    value = fn(*args)
    return clock_ms(), value


def publish(path, data):
    staging = path.with_suffix(path.suffix + ".tmp")
    with staging.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    os.replace(staging, path)


def saved_reference(path):
    try:
        row = json.loads(path.read_text())
        src = row["source"]
        if row.get("strategy_id") == STRATEGY and src["wallet"] == WALLET:
            return {k: src[k] for k in ("stats","closed","history","latest_trade_at") if k in src}
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return {}


class JamesWorker:
    def __init__(self, ledger, feed, *, started_ms=None, previous_source=None):
        self.ledger = ledger
        self.feed = feed
        self.started_ms = clock_ms() if started_ms is None else started_ms
        self.fence = self.started_ms
        self.verified = False
        self.health = {"activity_ms": None, "books_ms": None, "settlement_ms": None,
                       "gap_ms": None, "poll_seconds": POLL_MS // 1000}
        self.source = {"wallet": WALLET, "profile": PROFILE, "history": [], **(previous_source or {})}
        # Archive pagination and quote/settlement errors cannot block the wallet listener.
        self.feed_pool = ThreadPoolExecutor(2)
        self.market_pool = ThreadPoolExecutor(6)
        self.settle_pool = ThreadPoolExecutor(2)
        self.history_pool = ThreadPoolExecutor(2)
        self.running, self.due, self.errors, self.metadata = {}, {}, {}, {}

    def close(self):
        for pool in (self.feed_pool, self.market_pool, self.settle_pool, self.history_pool):
            pool.shutdown(wait=True, cancel_futures=True)

    def submit(self, pool, key, now, interval, fn, *args):
        if key in self.running or self.due.get(key, 0) > now:
            return
        self.running[key] = pool.submit(timed, fn, *args)
        self.due[key] = now + interval

    def quotes(self, job, cached):
        if cached is None or clock_ms() - cached[0] >= 30_000:
            market, rate = self.feed.metadata(job)
            cached = clock_ms(), market, rate
        _, market, rate = cached
        if job["condition"] != market["condition"] or not set(job["tokens"]) <= set(market["tokens"]):
            raise ValueError("市场标识与已核对的元信息不符")
        books = self.feed.books(market, job["tokens"], rate) if rate is not None else {}
        return cached, books

    def new_trades(self, rows, received, now):
        last = self.health["activity_ms"] or self.started_ms
        if received - last > GAP_MS:
            # The time/order of fills missed during the interruption is unknown.
            self.fence = received
            self.health["gap_ms"] = received
        self.health["activity_ms"] = received
        self.source["history"] = rows[:30]
        self.source["latest_trade_at"] = rows[0]["at"] if rows else None
        records = [{**r, "observed_ms": received} for r in rows
                   if self.fence < r["at"] * 1000 <= received]
        self.ledger.observe(records, now)

    def drain(self, now):
        for key, future in list(self.running.items()):
            if not future.done():
                continue
            del self.running[key]
            kind, slug = key
            try:
                completed, result = future.result()
            except ERRORS as exc:
                self.errors[key] = f"{LABELS[kind]} {slug} · {problem(exc)}".strip()
                if kind == "profile":
                    self.verified = False
                if kind in ("stats", "closed", "profile"):
                    self.due[key] = now + 15_000
                continue
            self.errors.pop(key, None)
            if kind == "profile":
                self.verified = bool(result)
            elif kind == "activity":
                self.new_trades(result, completed, max(now, completed))
            elif kind == "book":
                cached, books = result
                self.metadata[slug] = cached
                self.ledger.process(cached[1], books, max(now, completed))
                if books:
                    self.health["books_ms"] = completed
            elif kind == "settle":
                self.health["settlement_ms"] = completed
                if result is not None:
                    self.ledger.settle(slug, result, max(now, completed))
            else:
                self.source[kind] = result

    def plan_markets(self, now):
        jobs = self.ledger.jobs(now)
        holdings = self.ledger.unsettled()
        # Limit concurrent external work, rotating all markets by previous poll.
        # New markets start ahead of previously marked inventory.
        for kind, items, pool, limit in (("book", jobs, self.market_pool, 6),
                                         ("settle", holdings, self.settle_pool, 2)):
            keys = {(kind, j["slug"]) for j in items}
            for key in list(self.due):
                if key[0] == kind and key not in keys and key not in self.running:
                    self.due.pop(key, None)
                    self.errors.pop(key, None)
                    if kind == "book":
                        self.metadata.pop(key[1], None)
            free = limit - sum(k[0] == kind for k in self.running)
            available = [j for j in items if (kind,j["slug"]) not in self.running
                         and self.due.get((kind,j["slug"]), 0) <= now]
            available.sort(key=lambda j: self.due.get((kind,j["slug"]), 0))
            for job in available[:free]:
                key = kind, job["slug"]
                if kind == "book":
                    self.submit(pool, key, now, POLL_MS, self.quotes, job, self.metadata.get(key[1]))
                else:
                    # Resolution may precede an estimated end date.
                    self.submit(pool, key, now, 30_000, self.feed.resolve, job)

    def step(self):
        now = clock_ms()
        self.drain(now)
        self.submit(self.feed_pool, ("profile",""), now, 3_600_000, self.feed.profile)
        if self.verified:
            since = max(self.fence // 1000, now // 1000 - 60)
            self.submit(self.feed_pool, ("activity",""), now, POLL_MS, self.feed.trades, since)
        for kind in ("stats","closed"):
            self.submit(self.history_pool, (kind,""), now, 3_600_000, getattr(self.feed,kind))
        self.plan_markets(now)

    def snapshot(self):
        now = clock_ms()
        self.drain(now)
        errors = [v for k,v in self.errors.items() if k[0] not in ("closed","stats")]
        reference_errors = [v for k,v in self.errors.items() if k[0] in ("closed","stats")]
        recent = self.health["activity_ms"]
        health = {**self.health, "heartbeat_ms": now, "errors": errors, "reference_errors": reference_errors,
                  "ok": bool(self.verified and recent and 0 <= now - recent <= 15_000 and not errors)}
        self.ledger.set_health(health)
        return {**self.ledger.snapshot(now), "strategy_id": STRATEGY, "as_of": now // 1000,
                "mode": "PAPER_ONLY", "health": health, "source": self.source}


def main():
    cmd = argparse.ArgumentParser(description="James 高胜率事件独立模拟实验")
    cmd.add_argument("--data-dir", type=Path, required=True)
    cmd.add_argument("--status-file", type=Path, required=True)
    args = cmd.parse_args()
    args.data_dir.mkdir(exist_ok=True, parents=True)
    args.status_file.parent.mkdir(exist_ok=True, parents=True)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    with (args.data_dir / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ledger = JamesLedger(args.data_dir / "james-paper.sqlite3")
        worker = JamesWorker(ledger, JamesFeed(), previous_source=saved_reference(args.status_file))
        try:
            next_report = 0.
            while not stop.is_set():
                worker.step()
                if time.monotonic() >= next_report:
                    publish(args.status_file, worker.snapshot())
                    next_report = time.monotonic() + 2
                stop.wait(.25)
        finally:
            worker.close()
            ledger.close()


if __name__ == "__main__":
    main()
