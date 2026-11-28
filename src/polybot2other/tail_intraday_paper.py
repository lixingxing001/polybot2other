"""Five-minute decisions on daily BTC settlement markets. Public Paper runner only."""

from __future__ import annotations

import json
import time
from http.client import HTTPConnection, HTTPException

from . import tail_intraday_direct
from .tail_intraday_ledger import IntradayLedger, baseline_periods
from .tail_intraday_market import (
    ENTRY_GRACE,
    INTERVAL,
    IntradayFeed,
    horizon_history,
    upcoming,
)
from .tail_paper import StatusHandler, TailRunner, problem, run_service


def read_baseline(now):
    conn = HTTPConnection("127.0.0.1", 8795, timeout=2)
    try:
        conn.request("GET", "/api/status")
        res = conn.getresponse()
        if res.status != 200:
            raise ValueError("原版日度模拟盘暂不可用")
        return baseline_periods(json.load(res), now)
    finally:
        conn.close()


class IntradayRunner(TailRunner):
    def __init__(self, ledger, feed):
        super().__init__(ledger, feed)
        self.first_slot = ledger.start_at(int(time.time()))
        self.direct_settle_at = 0
        self.warmed = False
        self.retry_at = 0
        self.baseline_at = 0
        with ledger.db:
            ledger.db.execute("INSERT OR IGNORE INTO runtime VALUES ('direct_since',?)", (str(int(time.time())),))
        self.checked_slot = None
        self.pending = None
        self.error = ""

    def tick(self, now):
        self.advance_positions(now)
        now = int(time.time())
        slot = now // INTERVAL * INTERVAL
        p = upcoming(slot)
        if self.pending and self.pending["cut"] < slot:
            self.ledger.miss_slot(self.pending, now, self.error or "本轮未取得完整行情")
            self.pending = None
        if self.checked_slot != slot:
            self.ledger.record_downtime(self.first_slot, slot, now)
            self.checked_slot = slot
        if (
            not self.ledger.seen(str(slot))
            and now >= self.first_slot
            and now >= self.retry_at
        ):
            if now >= slot + ENTRY_GRACE:
                self.ledger.miss_slot(
                    p,
                    now,
                    self.error
                    if self.pending and self.error
                    else "本轮未在有效时间内取得行情",
                )
                self.pending = None
            else:
                self.pending = p
                self.retry_at = now + 10
                try:
                    view, book = self.feed.scan_slot(self.ledger.db, p)
                    recorded = self.ledger.record_slot(
                        view, book, time.time_ns() // 1_000_000
                    )
                    self.warmed = True
                    self.pending = None
                    self.error = ""
                    self.ledger.remember(
                        "feed",
                        {
                            "ok": recorded,
                            "at": int(time.time()),
                            "message": "行情已核验" if recorded else "本轮行情到达过晚",
                        },
                    )
                    if recorded:
                        tail_intraday_direct.compare(self.ledger.db, self.feed, view, book)
                except (
                    OSError,
                    HTTPException,
                    ValueError,
                    TypeError,
                    KeyError,
                    IndexError,
                ) as exc:
                    self.error = problem(exc)
                    self.ledger.remember(
                        "feed",
                        {"ok": False, "at": int(time.time()), "message": self.error},
                    )
        elif not self.warmed and now < self.first_slot and now >= self.retry_at:
            # Load completed history ahead of the first clock tick. Never replay entries at past quotes.
            self.retry_at = now + 10
            try:
                horizon_history(self.ledger.db, p)
                self.warmed = True
            except (OSError, HTTPException, ValueError) as exc:
                self.ledger.remember(
                    "feed",
                    {"ok": False, "at": int(time.time()), "message": problem(exc)},
                )
        now = int(time.time())
        if now >= self.direct_settle_at:
            self.direct_settle_at = now + 60
            tail_intraday_direct.resolve(self.ledger.db, self.feed, now)
        if now >= self.baseline_at:
            self.baseline_at = now + 60
            try:
                self.ledger.remember("baseline", read_baseline(now))
                self.ledger.remember("baseline_at", now)
            except (OSError, HTTPException, ValueError, TypeError, KeyError) as exc:
                self.ledger.remember(
                    "baseline_error", {"at": now, "message": problem(exc)}
                )


class IntradayHandler(StatusHandler):
    def do_GET(self):
        if not self.path.startswith("/api/decision/"):
            return super().do_GET()
        slot = self.path.removeprefix("/api/decision/")
        if not (0 < len(slot) <= 11 and slot.isascii() and slot.isdigit() and int(slot) > 0
                and int(slot) % INTERVAL == 0):
            return self.send_json({"error": "判断时间无效"}, 400)
        row = IntradayLedger.decision_detail(self.server.db_path, int(slot))
        if row is None:
            return self.send_json({"error": "没有该轮判断记录"}, 404)
        self.send_json(row)


def main():
    run_service(
        IntradayLedger,
        IntradayRunner,
        IntradayFeed,
        "tail-daily-5m.sqlite3",
        8797,
        "BTC 日度五分钟模拟盘",
        quote_period=upcoming,
        handler=IntradayHandler,
    )


if __name__ == "__main__":
    main()
