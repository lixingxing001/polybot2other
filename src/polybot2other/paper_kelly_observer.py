"""Forward-only $5 Paper observation of the frozen Kelly campaign's raw opportunities."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, closing
import json
import logging
import os
from pathlib import Path
import signal
import sqlite3
import tempfile
import threading
import time

import httpx

from . import main_r1_paper as r1
from .main_r1_execution import _fee_safe_ceiling
from .managed_live_book import fresh_book
from .models import MarketRound
from .paper_execution import ExecutionPolicy, buy_terms, checked_info, sweep_book

STRATEGY = "KELLY_RAW_FIXED_5_PAPER_V1"
SOURCE = "KELLY_R1_PAPER_V1"
IDENTITY = "KELLY_INDEPENDENT_PROBABILITY_PAPER_V1"
INITIAL = 1000
STAKE = 5
MICRO = 1_000_000
POLICY = ExecutionPolicy()
MAX_SIGNAL_AGE = 3.0
EXPECTED_ERRORS = (ValueError, TypeError, KeyError, OSError, httpx.HTTPError)


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def source_connection(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    identity = db.execute("SELECT identity FROM kelly_probability_identity WHERE id=1").fetchone()
    if not identity or identity[0] != IDENTITY:
        db.close()
        raise ValueError("信号数据库身份不匹配")
    return db


class Observer:
    def __init__(self, db, source, campaign, exchange, clock=time.time):
        self.db, self.source, self.exchange, self.clock = db, source, exchange, clock
        self.config = campaign["config"]
        self.campaign = campaign["config_id"]
        if self.config["strategy_id"] != SOURCE or self.config["mode"] != "PAPER_ONLY":
            raise ValueError("信号来源必须是指定凯利模拟盘")
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE IF NOT EXISTS run (
                id INTEGER PRIMARY KEY CHECK(id=1), strategy TEXT NOT NULL, source_id TEXT NOT NULL,
                source_start REAL NOT NULL, start_at REAL NOT NULL, cursor INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS observations (
                round_id TEXT PRIMARY KEY, decision_at REAL NOT NULL, ends_at REAL NOT NULL,
                side TEXT NOT NULL, snapshot_id TEXT NOT NULL, raw TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'SEEN', reason TEXT NOT NULL DEFAULT '',
                submitted REAL, due REAL, deadline REAL, token TEXT, terms TEXT, submission_book TEXT,
                arrival_book TEXT, fill TEXT, cost INTEGER NOT NULL DEFAULT 0,
                fees INTEGER NOT NULL DEFAULT 0, quantity INTEGER NOT NULL DEFAULT 0,
                outcome TEXT, settled REAL, payout INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS observations_state ON observations(state,decision_at);
        """)
        with db:
            db.execute("INSERT OR IGNORE INTO run VALUES(1,?,?,?,?,0)",
                       (STRATEGY, self.campaign, campaign["start_at"], clock()))
        run = db.execute("SELECT * FROM run").fetchone()
        if (run["strategy"], run["source_id"], run["source_start"]) != (
                STRATEGY, self.campaign, campaign["start_at"]):
            raise ValueError("观察组账本已绑定其他实验")
        self.start = run["start_at"]
        self.source_read_at = None

    def capture(self):
        cursor = self.db.execute("SELECT cursor FROM run").fetchone()[0]
        rows = self.source.execute("""
            SELECT rowid AS seq,round_id,decision_at,ends_at,side,snapshot_id,signal_family,provenance_json
            FROM kelly_probability_observations WHERE rowid>? ORDER BY rowid LIMIT 128
        """, (cursor,)).fetchall()
        self.source_read_at = self.clock()
        if not rows:
            return
        with self.db:
            for row in rows:
                if row["decision_at"] >= self.start and row["signal_family"] == "MAIN":
                    self.db.execute("""INSERT OR IGNORE INTO observations
                        (round_id,decision_at,ends_at,side,snapshot_id,raw) VALUES(?,?,?,?,?,?)""",
                        tuple(row[k] for k in ("round_id", "decision_at", "ends_at", "side",
                                               "snapshot_id", "provenance_json")))
            self.db.execute("UPDATE run SET cursor=? WHERE id=1", (rows[-1]["seq"],))

    def summary(self):
        sums = self.db.execute("""
            SELECT count(*) signals, count(submitted) attempts, count(*) FILTER(WHERE quantity>0) fills,
                   count(*) FILTER(WHERE state='OPEN') positions, count(settled) settled,
                   count(*) FILTER(WHERE state='PENDING') pending,
                   count(*) FILTER(WHERE state='NO_EVIDENCE') missing,
                   count(*) FILTER(WHERE state='UNFILLED') unfilled,
                   count(*) FILTER(WHERE state='SKIPPED') skipped,
                   coalesce(sum(payout-cost) FILTER(WHERE state='SETTLED'),0) pnl,
                   coalesce(sum(cost) FILTER(WHERE state='OPEN'),0) open_cost,
                   coalesce(sum(fees),0) fees
            FROM observations""").fetchone()
        data = dict(sums)
        for name in ("pnl", "fees", "open_cost"):
            data[name] /= MICRO
        data["available"] = round(INITIAL + data["pnl"] - data["open_cost"] - STAKE * data["pending"], 6)
        return data

    def finish(self, row, state, reason):
        with self.db:
            self.db.execute("UPDATE observations SET state=?,reason=? WHERE round_id=? AND state=?",
                            (state, reason, row["round_id"], row["state"]))

    @staticmethod
    def book_evidence(book):
        return {k: book[k] for k in ("token_id", "source_ms", "received_ms", "tick_size",
                                      "best_bid", "best_ask", "asks")}

    def submit(self, row):
        now = self.clock()
        decision = row["decision_at"]
        if not 0 <= now - decision <= MAX_SIGNAL_AGE or now >= row["ends_at"]:
            return self.finish(row, "SKIPPED", "发现时信号已过期")
        if self.summary()["available"] < STAKE:
            return self.finish(row, "SKIPPED", "模拟账户可用资金不足 $5")
        try:
            raw = json.loads(row["raw"])
            market, sig = MarketRound(**raw["market"]), raw["signal"]
            if (raw["config_id"] != self.campaign or row["side"] not in ("Up", "Down")
                    or market.round_id != row["round_id"] or market.ends_at != row["ends_at"]
                    or sig["side"] != row["side"] or not row["snapshot_id"]):
                return self.finish(row, "NO_EVIDENCE", "原信号与市场或实验不匹配")
            token = market.up_token if row["side"] == "Up" else market.down_token
            info = checked_info(self.exchange.market_info(market))
            if any(float(info[k]) != float(raw[k]) for k in ("fee_rate", "fee_exponent")):
                return self.finish(row, "NO_EVIDENCE", "信号与官方费率不一致")
            main = self.config["base_main"]
            score, edge = sig["confidence"], main["min_edge"]
            ceiling = round(min(main["max_entry_price"], max(sig["entry_price"], score - edge)), 4)
            limit = _fee_safe_ceiling(score, edge, ceiling, info)
            if limit is None:
                return self.finish(row, "SKIPPED", "当前价格精度下没有合适限价")
            book = self.exchange.rest_book(token)
            submitted = self.clock()
            if not fresh_book(book, token, submitted):
                return self.finish(row, "NO_EVIDENCE", "提交时没有新鲜的官方盘口")
            if submitted - decision > MAX_SIGNAL_AGE or submitted + POLICY.arrival_floor_seconds >= market.ends_at:
                return self.finish(row, "SKIPPED", "取得盘口时信号已过期")
            try:
                terms = buy_terms(STAKE, limit, info, book)
            except ValueError as exc:
                return self.finish(row, "SKIPPED", str(exc))
            quote = sweep_book(book, "BUY", terms["limit"], info, notional_budget=terms["notional_budget"])
            if not quote["full"] or not quote["shares"] or score - quote["cash"] / quote["shares"] + 1e-12 < edge:
                return self.finish(row, "SKIPPED", "当前卖盘无法按原信号的含费限价买足")
            due = submitted + POLICY.arrival_floor_seconds
            deadline = min(due + POLICY.max_poll_lateness_seconds, market.ends_at)
            evidence = encode(self.book_evidence(book))
        except EXPECTED_ERRORS:
            return self.finish(row, "NO_EVIDENCE", "提交时未取得可验证的市场或盘口数据")
        with self.db:
            self.db.execute("""UPDATE observations SET state='PENDING', reason='等待到达盘口',
                submitted=?,due=?,deadline=?,token=?,terms=?,submission_book=?
                WHERE round_id=? AND state='SEEN'""",
                (submitted, due, deadline, token, encode(terms), evidence, row["round_id"]))

    def match(self, row):
        now = self.clock()
        if now < row["due"]:
            return
        if now > row["deadline"] or now >= row["ends_at"]:
            return self.finish(row, "NO_EVIDENCE", "到达窗口内没有取得可验证的官方盘口")
        try:
            book = self.exchange.rest_book(row["token"])
            received = book["received_ms"] / 1000
            terms = json.loads(row["terms"])
            if (not fresh_book(book, row["token"], self.clock())
                    or not row["due"] <= received <= row["deadline"] or received >= row["ends_at"]
                    or str(book["tick_size"]) != str(terms["info"]["tick_size"])):
                return  # Retry only inside the original arrival window.
            fill = sweep_book(book, "BUY", terms["limit"], terms["info"],
                              notional_budget=terms["notional_budget"], fraction=POLICY.depth_fraction)
            cost, fees, qty = (round(fill[k] * MICRO) for k in ("cash", "fee", "shares"))
            if not (0 <= fees <= cost <= STAKE * MICRO) or (qty > 0 and cost <= 0):
                return self.finish(row, "NO_EVIDENCE", "成交费用与预算无法核对")
            evidence = encode(self.book_evidence(book))
        except EXPECTED_ERRORS:
            return
        if qty:
            state, reason = "OPEN", "已买入，等官方结算" if fill["full"] else "部分买入，等官方结算"
        else:
            state, reason = "UNFILLED", "订单到达时限价内没有可成交份额"
        with self.db:
            self.db.execute("""UPDATE observations SET state=?,reason=?,cost=?,fees=?,quantity=?,
                arrival_book=?,fill=? WHERE round_id=? AND state='PENDING'""",
                (state, reason, cost, fees, qty, evidence, encode(fill), row["round_id"]))

    def settle(self):
        now = self.clock()
        for row in self.db.execute("SELECT * FROM observations WHERE state='OPEN' AND ends_at<=?", (now,)).fetchall():
            label = self.source.execute("""SELECT outcome,label_observed_at,label_source FROM
                kelly_probability_observations WHERE round_id=?""", (row["round_id"],)).fetchone()
            if not label or label["label_source"] != "Gamma:outcomePrices" or label["outcome"] not in ("Up", "Down"):
                continue
            when = label["label_observed_at"]
            if not isinstance(when, (int, float)) or not row["ends_at"] <= when <= now:
                continue
            payout = row["quantity"] if label["outcome"] == row["side"] else 0
            with self.db:
                self.db.execute("""UPDATE observations SET state='SETTLED',reason='已按官方结果结算',
                    outcome=?,settled=?,payout=? WHERE round_id=? AND state='OPEN'""",
                    (label["outcome"], when, payout, row["round_id"]))

    def step(self):
        for row in self.db.execute("SELECT * FROM observations WHERE state='PENDING' ORDER BY due").fetchall():
            self.match(row)
        self.capture()
        self.settle()
        for row in self.db.execute("SELECT * FROM observations WHERE state='SEEN' ORDER BY decision_at").fetchall():
            self.submit(row)

    def snapshot(self, error=None):
        latest = []
        for row in self.db.execute("""SELECT round_id,side,decision_at,state,reason,cost,fees,quantity,
            payout,settled,outcome FROM observations ORDER BY decision_at DESC, round_id DESC LIMIT 30"""):
            details = dict(row)
            for k in ("cost", "fees", "quantity", "payout"):
                details[k] /= MICRO
            details["price"] = (row["cost"] - row["fees"]) / row["quantity"] if row["quantity"] else None
            details["pnl"] = (row["payout"] - row["cost"]) / MICRO if row["settled"] is not None else None
            latest.append(details)
        return {"strategy_id": STRATEGY, "mode": "PAPER_ONLY", "source_id": self.campaign,
                "start_at": self.start, "as_of": self.clock(), "source_read_at": self.source_read_at,
                "initial": INITIAL, "stake": STAKE, "error": error, "summary": self.summary(), "recent": latest}


def publish(folder, snapshot):
    fd, path = tempfile.mkstemp(dir=folder, prefix=".status-")
    try:
        with os.fdopen(fd, "w") as out:
            out.write(encode(snapshot))
            os.fchmod(out.fileno(), 0o644)
        os.replace(path, folder / "status.json")
    finally:
        Path(path).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("/source"))
    parser.add_argument("--data", type=Path, default=Path("/observer"))
    parser.add_argument("--public", type=Path, default=Path("/public"))
    args = parser.parse_args()
    campaign = json.loads((args.source / "campaign.json").read_bytes())
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    with ExitStack() as stack:
        stack.callback(r1.WriterLock(args.data).close)
        source = stack.enter_context(closing(source_connection(args.source / "probabilities.sqlite3")))
        db = stack.enter_context(closing(sqlite3.connect(args.data / "observer.sqlite3")))
        settings = r1.build_settings({**campaign["config"], "strategy_id": r1.KEY}, args.data)
        exchange = r1.PublicExchange(settings)
        stack.callback(exchange.close)
        observer = Observer(db, source, campaign, exchange)
        next_export = 0
        while not stop.is_set():
            error = None
            try:
                observer.step()
            except sqlite3.OperationalError:
                logging.exception("Observer database unavailable")
                error = "信号或观察账本暂不可读，正在重试"
            if time.monotonic() >= next_export:
                publish(args.public, observer.snapshot(error))
                next_export = time.monotonic() + 2
            stop.wait(1 if error else .25)


if __name__ == "__main__":
    main()
