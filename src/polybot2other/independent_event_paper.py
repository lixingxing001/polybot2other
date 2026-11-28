"""Scan public event markets, evaluate their outcomes and maintain an isolated Paper account."""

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
from urllib.error import HTTPError, URLError

from .event_price_benchmark import DELAY_MS, DEADLINE_MS, RETRY_MS
from .independent_event_feed import EDGE, FOCUS_SAMPLE_LIMIT, MIN_EVENTS, MIN_WEEKS, horizon_band, minimum_samples
from .independent_event_ledger import STRATEGY, EventLedger

ERRORS = (OSError, HTTPException, ValueError, TypeError, LookupError, ArithmeticError, RuntimeError)
DECISION_WINDOW_MS = 90_000


def confirmation_retryable(exc):
    if isinstance(exc, HTTPError):
        return exc.code in (408, 429) or 500 <= exc.code <= 599
    return (isinstance(exc, (TimeoutError, ConnectionError, URLError, HTTPException)) or
            isinstance(exc, ValueError) and str(exc) == "盘口已过期")


def clock_ms():
    return int(time.time() * 1000)


def publish(path, snapshot):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(snapshot, handle, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    os.replace(tmp, path)


class EventWorker:
    def __init__(self, ledger, feed, poll_seconds=15, clock=clock_ms):
        self.ledger, self.feed, self.poll, self.clock = ledger, feed, poll_seconds, clock
        self.markets, self.errors, self.tasks, self.next_due = {}, {}, {}, {}
        self.samples = []
        self.sample_requests = {}
        self.latest_decisions = {}
        self.health = {
            "scan_ms": None,
            "discovery_ms": None,
            "history_ms": None,
            "settlement_ms": None,
            "market_count": 0,
            "sample_count": 0,
            "poll_seconds": poll_seconds,
        }
        self.book_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="event-book")
        self.benchmark_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="event-price-control")
        self.discovery_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="event-markets")
        self.history_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="event-history")
        self.settle_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="event-settle")

    def close(self):
        for pool in (self.book_pool, self.benchmark_pool, self.discovery_pool, self.history_pool, self.settle_pool):
            pool.shutdown(wait=True, cancel_futures=True)

    def _submit(self, key, pool, fn, args, now, interval):
        if key in self.tasks or now < self.next_due.get(key, 0):
            return
        self.tasks[key] = (pool.submit(fn, *args), args, now)
        self.next_due[key] = now + interval

    def _decide(self, args, now, cycle, raw, error=None):
        market, token = args

        def estimate(effective, quote):
            return self.feed.evaluate(
                market, token, effective, now // 1000, self.samples, quote_price=quote
            )

        if error is None and (
            self.health["discovery_ms"] is None or now - self.health["discovery_ms"] > 180_000
        ):
            error = "市场发现数据已过期，等待重新核对"
        result = self.ledger.consider(market, token, raw, now, cycle, estimate, issue=error)
        self.latest_decisions[("book", market["condition"], token)] = result
        self.health["scan_ms"] = now
        request_key = (result["condition"], token)
        if result["price_band"] and result["horizon_band"]:
            self.sample_requests[request_key] = result
        elif result["source_ms"] is not None:
            self.sample_requests.pop(request_key, None)

    def history_needs(self, now):
        # Count distinct parents seen at an executable price. Coverage depends
        # only on missing sample counts or weeks, never on wins or model edge.
        self.sample_requests = {
            k: r for k, r in self.sample_requests.items()
            if 0 <= now - r["at"] <= 20 * 60_000 and r["horizon_band"] == horizon_band(r["end"] - now // 1000)
        }
        groups, gaps = {}, {}
        for r in self.sample_requests.values():
            price = r.get("effective_price")
            required = minimum_samples(price) if price is not None else MIN_EVENTS
            # FIFO still covers every category; only spend focused requests on
            # prices for which the strict edge is mathematically attainable.
            if required is None or required > FOCUS_SAMPLE_LIMIT:
                continue
            gap = max(required - r["n"], MIN_WEEKS - r["weeks"], 0)
            if not gap:
                continue
            key = r["category"], r["side"], r["price_band"], r["horizon_band"]
            groups.setdefault(key, set()).add(r["event"])
            if price is not None:
                gaps[key] = min(gaps.get(key, gap), gap)
        needs = []
        for key, events in sorted(groups.items()):
            record = dict(zip(("category", "side", "price_band", "horizon_band"), key), events=len(events))
            if key in gaps:
                record["sample_gap"] = gaps[key]
            needs.append(record)
        return sorted(needs, key=lambda r: r.get("sample_gap", MIN_EVENTS))

    def _drain(self):
        for key, (future, args, cycle) in list(self.tasks.items()):
            if not future.done():
                continue
            del self.tasks[key]
            kind = key[0]
            now = self.clock()
            try:
                result = future.result()
                if kind == "discover":
                    current = {m["condition"]: m for m in result if m["end"] * 1000 > now}
                    self.markets = current
                    self.health.update(discovery_ms=now, market_count=len(current))
                elif kind == "history":
                    self.samples = result
                    self.health.update(history_ms=now, sample_count=len(result),
                                       history_focus=getattr(self.feed, "history_focus", {}))
                elif kind == "mark" or (kind == "book" and now >= args[0]["end"] * 1000):
                    self.ledger.mark_open_assets(*args, result, now)
                elif kind == "book":
                    self._decide(args, now, cycle, result)
                elif kind == "benchmark":
                    self.ledger.benchmark.read_book(*args, result, now)
                elif kind == "settle":
                    if result is not None:
                        self.ledger.settle(args[0], result, now)
                    self.health["settlement_ms"] = now
                self.errors.pop(key, None)
            except ERRORS as exc:
                label = {
                    "discover": "发现市场",
                    "history": "校准样本",
                    "book": "盘口或概率",
                    "mark": "持仓估值盘口",
                    "benchmark": "基准确认盘口",
                    "settle": "官方结果",
                }[kind]
                error = f"{label} · {str(exc)[:125] or type(exc).__name__}"
                if kind in {"book", "mark"} and isinstance(exc, ValueError) and str(exc) == "盘口已过期":
                    self.errors.pop(key, None)
                else:
                    self.errors[key] = error
                if kind == "book" and now < args[0]["end"] * 1000:
                    self._decide(args, now, cycle, None, error)
                elif kind == "benchmark":
                    self.ledger.benchmark.read_book(*args, None, now, error, retryable=confirmation_retryable(exc))
                    self.errors.pop(key, None)
                if kind in {"discover", "history"}:
                    self.next_due[key] = min(self.next_due[key], now + 15_000)

    def step(self):
        self._drain()
        now = self.clock()
        self._submit(
            ("discover",), self.discovery_pool, self.feed.discover, (now // 1000,), now, 60_000
        )
        if ("history",) not in self.tasks and now >= self.next_due.get(("history",), 0):
            self._submit(("history",), self.history_pool, self.feed.refresh_history,
                         (now // 1000, self.history_needs(now)), now, 45_000)
        assets = {(m["condition"], token): m for m, token in self.ledger.open_assets()}
        held = {cond: m for (cond, _), m in assets.items()}
        keys = {}
        for cond, m in self.markets.items():
            if m["end"] * 1000 > now:
                for token in m["tokens"]:
                    keys[("book", cond, token)] = (m, token)
        due_forecasts = {m["condition"]: m for m in self.ledger.forecasts_due(now // 1000)}
        urgent = {}
        for row in self.ledger.benchmark.active():
            m = json.loads(row["market"])
            cond, token = row["condition"], row["token"]
            key = ("benchmark", cond, token)
            if row["state"] == "PENDING":
                if now > row["first_ms"] + DEADLINE_MS:
                    self.ledger.benchmark.expire(now)
                elif now >= m["end"] * 1000:
                    self.ledger.benchmark.read_book(m, token, None, now, "市场已到期")
                elif now >= max(row["first_ms"] + DELAY_MS, row["next_ms"]):
                    keys[key] = (m, token)
                    urgent[key] = row["first_ms"]
            else:
                assets[cond, token] = m
                due_forecasts[cond] = m
                if now >= m["end"] * 1000:
                    held[cond] = m
        # A scheduled end can be kickoff. Continue valuing the shares we own
        # while waiting for the official payout, without sending an entry signal.
        for (cond, token), m in assets.items():
            if ("book", cond, token) not in keys:
                keys[("mark", cond, token)] = (m, token)
        for cond, m in (due_forecasts | held).items():
            keys[("settle", cond)] = (m,)
        # Farm out each order-book read separately so that a slow market never
        # makes a faster market's already-returned quote look current.
        for kind, cap, pool, method, period in (
            ("mark", 2, self.book_pool, self.feed.book, self.poll * 1000),
            ("book", 6, self.book_pool, self.feed.book, self.poll * 1000),
            ("benchmark", 3, self.benchmark_pool, self.feed.book, RETRY_MS),
            ("settle", 2, self.settle_pool, self.feed.resolution, 45_000),
        ):
            free = cap - sum(key[0] == kind for key in self.tasks)
            if pool is self.book_pool:
                free = min(free, 6 - sum(key[0] in {"mark", "book"} for key in self.tasks))
            candidates = sorted(
                (
                    k
                    for k in keys
                    if k[0] == kind and k not in self.tasks and now >= self.next_due.get(k, 0)
                ),
                key=lambda k: (k not in urgent, urgent.get(k, 0), self.next_due.get(k, 0), k[1] not in held, k),
            )
            for key in candidates[: max(0, free)]:
                if kind == "benchmark" and not self.ledger.benchmark.start_confirmation(key[1], key[2], now):
                    continue
                self._submit(key, pool, method, keys[key], now,
                             300_000 if kind == "settle" and key[1] not in held else period)
        for key in list(self.next_due):
            if key[0] in {"book", "mark", "settle", "benchmark"} and key not in keys and key not in self.tasks:
                self.next_due.pop(key, None)
                self.errors.pop(key, None)
                self.latest_decisions.pop(key, None)

    def decision_window(self, now):
        active = {
            ("book", m["condition"], token)
            for m in self.markets.values() if m["end"] * 1000 > now
            for token in m["tokens"]
        }
        groups = {"ready": 0, "out_of_scope": 0, "sample_short": 0, "other": 0}
        markets = set()
        best = None
        for key in active:
            r = self.latest_decisions.get(key)
            if r is None or not 0 <= now - r["at"] <= DECISION_WINDOW_MS:
                continue
            markets.add(r["condition"])
            # weeks is set by the evaluator, even for an out-of-range price.
            # Earlier execution, risk and quote checks do not run the evaluator.
            if r["weeks"] is None:
                group = "other"
            elif not r["price_band"] or not r["horizon_band"]:
                group = "out_of_scope"
            elif r["n"] < MIN_EVENTS or r["weeks"] < MIN_WEEKS:
                group = "sample_short"
            elif r["edge"] is not None:
                group = "ready"
                if best is None or (r["edge"], r["at"], key[2]) > (best["edge"], best["at"], best["token"]):
                    best = r
            else:
                group = "other"
            groups[group] += 1
        return {
            "window_seconds": DECISION_WINDOW_MS // 1000, "as_of_ms": now,
            "active_outcomes": len(active), "checked_outcomes": sum(groups.values()),
            "checked_markets": len(markets), "groups": groups, "best": best, "threshold": EDGE,
        }

    def snapshot(self):
        now = self.clock()
        errors = list(dict.fromkeys(self.errors.values()))[:8]
        discovered = self.health["discovery_ms"]
        scan = self.health["scan_ms"]
        alive = (
            discovered is not None
            and 0 <= now - discovered <= 180_000
            and (not self.markets or (scan is not None and 0 <= now - scan <= 90_000))
        )
        ongoing = {
            kind: sum(key[0] == kind for key in self.tasks)
            for kind in ("discover", "history", "book", "mark", "settle", "benchmark")
        }
        return {
            **self.ledger.snapshot(now),
            "decision_window": self.decision_window(now),
            "strategy_id": STRATEGY,
            "as_of": now // 1000,
            "mode": "PAPER_ONLY",
            "health": {
                **self.health,
                "ok": alive and not errors,
                "heartbeat_ms": now,
                "in_progress": ongoing,
                "quoted_outcomes": sum(
                    r["source_ms"] is not None and 0 <= now - r["source_ms"] <= 30_000
                    for r in self.latest_decisions.values()
                ),
                "checked_outcomes": len(self.latest_decisions),
                "quote_issues": list(
                    dict.fromkeys(r["reason"] for r in self.latest_decisions.values() if r["source_ms"] is None)
                )[:6],
                "errors": errors,
            },
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("/event-data"))
    parser.add_argument("--status-file", type=Path, default=Path("/public/status.json"))
    parser.add_argument("--poll-seconds", type=int, default=15)
    args = parser.parse_args()
    if args.poll_seconds < 1:
        parser.error("--poll-seconds must be positive")
    from .independent_event_feed import IndependentEventFeed

    args.data_dir.mkdir(exist_ok=True, parents=True)
    args.status_file.parent.mkdir(exist_ok=True, parents=True)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    with (args.data_dir / "writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ledger = EventLedger(args.data_dir / "event-value-v2.sqlite3")
        feed = IndependentEventFeed(cache_path=args.data_dir / "event-history.sqlite3")
        worker = EventWorker(ledger, feed, args.poll_seconds)
        try:
            next_report = 0.0
            while not stop.is_set():
                worker.step()
                if time.monotonic() >= next_report:
                    publish(args.status_file, worker.snapshot())
                    next_report = time.monotonic() + 2
                stop.wait(0.2)
        finally:
            worker.close()
            feed.close()
            ledger.close()


if __name__ == "__main__":
    main()
