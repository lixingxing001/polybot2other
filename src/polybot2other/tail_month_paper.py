"""Independent forward test for BTC monthly touch markets. No wallet or order client."""

from __future__ import annotations

import sqlite3
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException

from .tail_ledger import BOOKING
from .tail_market import GAMMA, public_json, timestamp
from .tail_month_ledger import MonthLedger
from .tail_month_market import SCAN_INTERVAL, MonthlyFeed, month_period
from .tail_paper import problem, run_service

INPUT_ERRORS = (
    OSError,
    HTTPException,
    ValueError,
    KeyError,
    TypeError,
    IndexError,
    ArithmeticError,
    sqlite3.Error,
)


class MonthlyRunner:
    def __init__(self, ledger, feed):
        self.ledger = ledger
        self.feed = feed
        self.retry_at = 0
        self.poll_at = {}
        self.market_states = {}
        self.fees = {}

    def market_state(self, row, now):
        token = row["token"]
        cached = self.market_states.get(token)
        if cached and cached[0] > now:
            return cached[1]
        m = public_json(GAMMA + "/markets/slug/" + row["slug"])
        receipt = self.feed.resolution_record(m, row, "Yes")
        halted = bool(m.get("closed") or m.get("acceptingOrders") is False)
        closed_at = timestamp(m["closedTime"]) if m.get("closedTime") else now
        result = halted, closed_at, receipt
        self.market_states[token] = (now + (45 if halted or now >= row["end_at"] else 180), result)
        return result

    def advance(self, now):
        grouped = defaultdict(list)
        for r in self.ledger.db.execute("SELECT * FROM rounds WHERE settlement IS NULL ORDER BY placed_ms"):
            grouped[r["token"]].append(dict(r))
        for token, rows in grouped.items():
            if self.poll_at.get(token, 0) > now:
                continue
            pending = any(r["status"] in BOOKING for r in rows)
            holding = any(r["filled"] for r in rows)
            self.poll_at[token] = now + (12 if pending or holding else 240)
            try:
                halted, closed_at, result = self.market_state(rows[0], now)
                # Both hypothetical portfolios see the same tape and the same exit book.
                queued = [r for r in rows if r["status"] in BOOKING]
                prints = self.feed.trades(min(queued, key=lambda r: r["placed_ms"])) if queued else []
                book = None
                for r in rows:
                    key = r["day"]
                    if r["status"] in BOOKING:
                        if halted:
                            with self.ledger.db:
                                self.ledger.db.execute(
                                    "UPDATE rounds SET expires=min(expires,?) WHERE day=?",
                                    (min(now, closed_at), key),
                                )
                        self.ledger.observe_prints(key, prints, now, paper_book=key.split("/")[1] + "/")
                        r = self.ledger.db.execute("SELECT * FROM rounds WHERE day=?", (key,)).fetchone()
                    if result:
                        self.ledger.settle(r, result, now, early_resolution=True)
                    elif r["filled"] and not halted and now < r["end_at"]:
                        if book is None:
                            book = self.feed.book({"token": token, "condition": r["condition_id"]})
                        fee = None
                        if r["status"] not in BOOKING and not r["recovered_qty"]:
                            cached = self.fees.get(token)
                            if not cached or now >= cached[0]:
                                self.fees[token] = (now + 900, self.feed.fee(r))
                            fee = self.fees[token][1]
                        self.ledger.position_book(r, book, fee)
            except INPUT_ERRORS as exc:
                for r in rows:
                    self.ledger.issue(r["day"], problem(exc))
        self.ledger.mark_drawdowns(now)

    def tick(self, now):
        self.advance(now)
        now = int(time.time())
        slot = now // SCAN_INTERVAL * SCAN_INTERVAL
        if self.ledger.scanned(slot) or now < self.retry_at:
            return
        self.retry_at = now + 30
        self.ledger.remember(
            "feed", {"ok": None, "at": now, "message": "正在读取本月合约、历史最低价和盘口"}
        )
        try:
            period = month_period(now)
            view = self.feed.scan_month(self.ledger.db, period, now)
            view["at"] = now
            chosen, _ = self.ledger.select(view)
            books = {}
            if chosen:
                with ThreadPoolExecutor(max_workers=3) as pool:
                    try:
                        books = {
                            r["token"]: b
                            for r, b in zip(chosen, pool.map(self.feed.book, chosen), strict=True)
                        }
                    except (OSError, ValueError, KeyError):
                        books = {}
            self.ledger.record_scan(view, books, time.time_ns() // 1_000_000)
            self.ledger.remember("feed", {"ok": True, "at": int(time.time()), "message": "扫描完成"})
            self.ledger.remember("next_scan", slot + SCAN_INTERVAL)
        except INPUT_ERRORS as exc:
            self.ledger.remember("feed", {"ok": False, "at": int(time.time()), "message": problem(exc)})
            self.ledger.remember("next_scan", self.retry_at)


def main():
    run_service(
        MonthLedger, MonthlyRunner, MonthlyFeed, "tail-monthly.sqlite3", 8796, "BTC 月度触价独立模拟盘"
    )


if __name__ == "__main__":
    main()
