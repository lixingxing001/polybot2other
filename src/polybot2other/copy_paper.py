"""Read-only public wallet follower with an independent Paper ledger."""

from __future__ import annotations

import argparse
import fcntl
import json
import re
import signal
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError

from .copy_ledger import FOLLOW_SECS, CopyLedger
from .copy_market import STRATEGY, CopyFeed, now_ms

FEED_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    LookupError,
    ArithmeticError,
    HTTPException,
    sqlite3.Error,
    StopIteration,
    RuntimeError,
)


def problem(exc):
    if isinstance(exc, HTTPError):
        return f"公开接口返回 HTTP {exc.code}"
    if isinstance(exc, ValueError):
        return str(exc)[:150]
    return f"公开数据暂不可用（{type(exc).__name__}）"


def activity_loop(db, feed, stop):
    while not stop.is_set():
        tick = time.monotonic()
        try:
            if db.get("source"):
                last = db.get("last_poll")
                # An outage keeps the older checkpoint. The entire paginated interval
                # must have arrived before advancing it. Old fills remain visible as skips.
                start = max(1, last - 900) if last else None
                records = feed.activity(start)
                db.observe(records, now_ms())
            db.put("heartbeat", int(time.time()))
        except FEED_ERRORS as exc:
            db.put("feed_error", problem(exc))
            db.put("heartbeat", int(time.time()))
        stop.wait(max(0.1, 2 - (time.monotonic() - tick)))


def portfolio_loop(db, feed, stop):
    while not stop.is_set():
        try:
            db.portfolio(feed.portfolio())
        except FEED_ERRORS as exc:
            db.put("portfolio_error", problem(exc))
        if stop.wait(30):
            return


def audit_loop(db, feed, stop):
    while not stop.is_set():
        try:
            db.put("index", {**feed.index_status(), "checked": int(time.time())})
        except FEED_ERRORS as exc:
            db.put("index", {"error": problem(exc), "checked": int(time.time())})
        try:
            if db.get("start"):
                recent = feed.verify_recent()
                missing = [
                    r
                    for r in recent
                    if not db.db.execute(
                        "SELECT 1 FROM signals WHERE key=?", (r["key"],)
                    ).fetchone()
                ]
                # Historical gaps beyond the normal overlap are logged without stale execution.
                # Leave the primary activity checkpoint untouched.
                with db.transaction():
                    for r in missing:
                        db.record(r, db.get("source"), db.get("start"), now_ms())
                    db.allocate()
                    db.put(
                        "audit",
                        {
                            "at": int(time.time()),
                            "checked": len(recent),
                            "recovered": len(missing),
                        },
                    )
        except FEED_ERRORS as exc:
            db.put("audit", {"at": int(time.time()), "error": problem(exc)})
        stop.wait(60)


def market_loop(db, feed, stop):
    fees = {}

    def quote(r):
        token = r["token"]
        if token not in fees or time.monotonic() >= fees[token][0]:
            fee = feed.fee({"token": token, "condition_id": r["cond"]})
            fees[token] = time.monotonic() + 300, fee
        return feed.book({"token": token, "condition": r["cond"]}), fees[token][1]

    with ThreadPoolExecutor(4) as pool:
        while not stop.is_set():
            try:
                now = int(time.time())
                with db.transaction():
                    db.expire(now)
                jobs = db.market_jobs(now)
                if db.get("feed_error") or now - db.get("last_poll", 0) > 15:
                    for r in jobs:
                        db.explain(r["token"], "等待公开成交流恢复")
                else:
                    tasks = {pool.submit(quote, r): r["token"] for r in jobs}
                    for task in as_completed(tasks):
                        token = tasks[task]
                        try:
                            book, fee = task.result()
                            if int(time.time()) - db.get(
                                "last_poll", 0
                            ) <= 15 and not db.get("feed_error"):
                                db.book(token, book, fee)
                        except FEED_ERRORS as exc:
                            db.explain(token, problem(exc))
                db.put("matcher", int(time.time()))
                db.put("matcher_error", None)
            except FEED_ERRORS as exc:
                db.put("matcher_error", problem(exc))
            stop.wait(2)


def holdings_loop(db, feed, stop):
    while not stop.is_set():
        errors = []
        for r in db.holdings():
            if stop.is_set():
                return
            try:
                payout = feed.payout(r)
                if payout is not None:
                    db.settle(r["token"], payout, now_ms())
                    continue
            except FEED_ERRORS as exc:
                errors.append(problem(exc))
            try:
                book = feed.book({"token": r["token"], "condition": r["cond"]})
                db.book(r["token"], book, None)
            except FEED_ERRORS as exc:
                errors.append(problem(exc))
        db.put("settle_error", errors[0] if errors else None)
        stop.wait(30)


def manual_sell(path, value, *, confirm):
    ledger = CopyLedger(path)
    with closing(ledger.db):
        if confirm:
            target = ledger.manual_sell_target(value, now_ms())
            if "receipt" in target:
                return target["receipt"]
            position = target["position"]
        else:
            position = ledger.manual_sell_position(value)
        book, fee = CopyFeed().manual_sell_inputs(position)
        if confirm:
            return ledger.manual_sell_confirm(value, book, fee, now_ms)
        return ledger.manual_sell_preview(value, book, fee, now_ms)


class StatusHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path not in ("/api/status", "/api/live-input", "/health"):
            self.send_error(404)
            return
        now = int(time.time())
        reader = CopyLedger.live_inputs if self.path == "/api/live-input" else CopyLedger.snapshot
        data = reader(self.server.ledger_path, now)
        status = 200
        if self.path == "/health":
            ok = (
                bool(data.get("start"))
                and 0 <= now - data.get("heartbeat", 0) < 30
                and 0 <= now - data.get("last_poll", 0) < FOLLOW_SECS
            )
            data = {"strategy": STRATEGY, "mode": "PAPER_ONLY", "ok": ok}
            status = 200 if ok else 503
        self.send_json(status, data)

    def send_json(self, status, data):
        body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path not in ("/api/manual-sell/preview", "/api/manual-sell/confirm"):
            return self.send_json(404, {"error": "模拟操作不存在"})
        if (self.client_address[0] != "127.0.0.1"
                or self.headers.get_all("Host") != [f"127.0.0.1:{self.server.server_port}"]
                or self.headers.get_all("X-Paper-Action") != ["manual-sell"]
                or "Origin" in self.headers or "Sec-Fetch-Site" in self.headers):
            return self.send_json(403, {"error": "请通过本机模拟面板操作"})
        confirm = self.path.endswith("/confirm")
        field = "quote_id" if confirm else "token"
        try:
            if (self.headers.get_content_type() != "application/json" or "Transfer-Encoding" in self.headers
                    or len(self.headers.get_all("Content-Length", [])) != 1):
                raise ValueError
            length = int(self.headers["Content-Length"])
            if not 0 < length <= 1024:
                raise ValueError
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(body, dict) or set(body) != {field} or not isinstance(body[field], str):
                raise ValueError
            value = body[field]
            if confirm:
                if not re.fullmatch(r"[0-9a-f]{32}", value):
                    raise ValueError
            elif not re.fullmatch(r"[0-9]{1,78}", value) or int(value) >= 2**256:
                raise ValueError
        except (ValueError, UnicodeError, RecursionError):
            return self.send_json(400, {"error": "模拟卖出请求参数无效"})

        try:
            result = manual_sell(self.server.ledger_path, value, confirm=confirm)
        except ValueError as exc:
            return self.send_json(409, {"error": problem(exc)})
        except FEED_ERRORS:
            return self.send_json(503, {"error": "暂时无法核实模拟持仓或市场行情，请稍后重试"})
        self.send_json(200, result)


def main():
    parser = argparse.ArgumentParser(description="Tsamam 跟单模拟盘")
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8798)
    args = parser.parse_args()
    args.data_dir.mkdir(parents=True, exist_ok=True)
    path = (args.data_dir / "copy-paper.sqlite3").resolve()
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())

    def run(job):
        ledger = CopyLedger(path)
        try:
            job(ledger, CopyFeed(), stop)
        finally:
            ledger.db.close()

    with (args.data_dir / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        CopyLedger(path, init=True).db.close()
        with ThreadingHTTPServer(("127.0.0.1", args.port), StatusHandler) as server:
            server.ledger_path = path
            server.timeout = 0.5
            threads = [
                threading.Thread(target=run, args=(job,), daemon=True)
                for job in (
                    activity_loop,
                    portfolio_loop,
                    market_loop,
                    holdings_loop,
                    audit_loop,
                )
            ]
            for thread in threads:
                thread.start()
            while not stop.is_set():
                server.handle_request()
            for thread in threads:
                thread.join(timeout=2)


if __name__ == "__main__":
    main()
