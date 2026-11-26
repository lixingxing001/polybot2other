"""Independent TAIL-R1 Paper service. Only public market data enters this process."""

from __future__ import annotations

import argparse
import fcntl
import json
import signal
import threading
import time
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError

from .tail_ledger import BOOKING, TailLedger
from .tail_market import PublicFeed, next_period, period


def problem(exc):
    if isinstance(exc, HTTPError):
        return f"公开接口返回 HTTP {exc.code}"
    if isinstance(exc, ValueError):
        return str(exc)[:180]
    return f"公开数据读取失败（{type(exc).__name__}）"


class TailRunner:
    def __init__(self, ledger, feed):
        self.ledger = ledger
        self.feed = feed
        self.scan_after = 0
        self.poll_after = {}

    def advance_positions(self, now):
        rows = self.ledger.active(now)
        for row in rows:
            day = row["day"]
            if self.poll_after.get(day, 0) > now:
                continue
            self.poll_after[day] = now + (60 if now >= row["end_at"] else 12)
            try:
                if row["status"] in BOOKING:
                    self.ledger.observe_prints(day, self.feed.trades(row), int(time.time()))
                    row = self.ledger.db.execute("SELECT * FROM rounds WHERE day=?", (day,)).fetchone()
                if now >= row["end_at"]:
                    settlement = self.feed.resolution(row)
                    if settlement:
                        self.ledger.settle(row, settlement, now)
                    continue
                if not row["filled"]:
                    continue
                book = self.feed.book({"token": row["token"], "condition": row["condition_id"]})
                fee = (
                    self.feed.fee(row)
                    if not row["recovered_qty"] and row["status"] not in BOOKING
                    else None
                )
                self.ledger.position_book(row, book, fee)
            except Exception as exc:
                self.ledger.issue(day, problem(exc))
        if len(self.poll_after) > 40:
            self.poll_after = {r["day"]: self.poll_after.get(r["day"], 0) for r in rows}

    def tick(self, now):
        self.advance_positions(now)
        now = int(time.time())
        p = next_period(now)
        previous = self.ledger.db.execute("SELECT value FROM runtime WHERE key='scheduled'").fetchone()
        old = json.loads(previous[0]) if previous else None
        if not old or old["day"] != p["day"]:
            if old:
                first, last = date.fromisoformat(old["day"]), date.fromisoformat(p["day"])
                for offset in range((last - first).days):
                    self.ledger.missed(period(first + timedelta(days=offset)))
            self.ledger.remember("scheduled", p)
            self.scan_after = 0
        formal = p["cut"] <= now
        if not formal or now < self.scan_after or self.ledger.seen(p["day"]):
            return
        self.scan_after = now + 10
        try:
            view = self.feed.scan(p, now)
            b = None
            if not view["reason"]:
                candidate = view["chosen"]
                b = self.feed.book(candidate)
                if not b["bids"] or not b["asks"]:
                    raise ValueError("缺少可核验的双边盘口")
                candidate["bid"] = b["bids"][0][0] / 1_000_000
                candidate["ask"] = b["asks"][0][0] / 1_000_000
                if not 0.03 <= candidate["bid"] <= 0.07:
                    view["reason"] = "当前可挂买价超出 3～7 美分"
                elif candidate["probability"] < candidate["bid"] + 0.03:
                    view["reason"] = "按当前挂单价计算，优势不足 3 个百分点"
            self.ledger.decide(view, b, time.time_ns() // 1_000_000)
            self.ledger.remember("observation", view)
            self.ledger.remember("feed", {"ok": True, "at": int(time.time()), "message": ""})
        except Exception as exc:
            self.ledger.remember("feed", {"ok": False, "at": int(time.time()), "message": problem(exc)})


class StatusHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        quotes = self.server.quotes
        if self.path == "/api/quotes" and quotes:
            body = {k: v for k, v in quotes.state.items() if k != "preview"}
            body.update(as_of=time.time(), mode="PAPER_ONLY", strategy=self.server.strategy)
        elif self.path in ("/health", "/api/status"):
            now = int(time.time())
            data = self.server.ledger_type.snapshot(self.server.db_path, now)
            age = now - (data.get("heartbeat") or 0)
            if self.path == "/health":
                body = {"ok": 0 <= age <= 180, "strategy": data["strategy"], "mode": "PAPER_ONLY", "heartbeat_age": age}
            else:
                body = data
                if quotes:
                    q = quotes.state
                    body["quote_interval"] = q["interval"]
                    preview = q.get("preview")
                    if preview and preview["event"] == data.get("scheduled", {}).get("event") and now < preview["cut"]:
                        body["observation"] = preview
                        body["feed"] = {"ok": q["ok"], "at": q["attempt_at"], "message": q["message"]}
        else:
            self.send_error(404)
            return
        self.send_json(body, 200 if self.path != "/health" or body["ok"] else 503)

    def send_json(self, body, status=200):
        payload = json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def run_service(ledger_type, runner_type, feed_type, filename, port, description, *, quote_period=None,
                daily_history=False, handler=StatusHandler):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=port)
    cfg = parser.parse_args()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    with (cfg.data_dir / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = cfg.data_dir / filename
        ledger = ledger_type(path)
        server = ThreadingHTTPServer(("127.0.0.1", cfg.port), handler)
        server.db_path = path
        server.ledger_type = ledger_type
        ledger.remember("heartbeat", int(time.time()))
        server.quotes = None
        quote_thread = None
        if quote_period:
            from .tail_quotes import DailyQuotes
            server.quotes = DailyQuotes(quote_period, daily_history)
            server.strategy = ledger_type.snapshot(path, int(time.time()))["strategy"]
            quote_thread = threading.Thread(target=server.quotes.run, args=(stop,), daemon=True)
            quote_thread.start()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        runner = runner_type(ledger, feed_type())
        try:
            while not stop.is_set():
                try:
                    runner.tick(int(time.time()))
                except Exception as exc:
                    ledger.remember("feed", {"ok": False, "at": int(time.time()), "message": problem(exc)})
                ledger.remember("heartbeat", int(time.time()))
                stop.wait(8)
        finally:
            stop.set()
            if quote_thread:
                quote_thread.join(timeout=1)
            server.shutdown()
            server.server_close()
            ledger.close()


def main():
    run_service(TailLedger, TailRunner, PublicFeed, "tail-r1.sqlite3", 8795, "TAIL-R1 独立日度模拟盘",
                quote_period=next_period, daily_history=True)


if __name__ == "__main__":
    main()
