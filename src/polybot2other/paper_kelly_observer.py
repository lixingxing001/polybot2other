"""Forward-only fixed-budget Paper observation of the frozen Kelly campaign's raw opportunities."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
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
from .kelly_observer_quotes import ObserverQuotes, quote_issue
from .kelly_paper import KellyPublicExchange
from .kelly_price_control import PriceControl
from .main_r1_execution import _fee_safe_ceiling
from .managed_live_book import fresh_book
from .models import MarketRound
from .split_settings import DEFAULT_LIMIT, parse_paper_limit, read_paper_limit
from .paper_execution import ExecutionPolicy, buy_terms, checked_info, sweep_book

STRATEGY = "KELLY_RAW_FIXED_5_PAPER_V1"
SOURCE = "KELLY_R1_PAPER_V1"
IDENTITY = "KELLY_INDEPENDENT_PROBABILITY_PAPER_V1"
INITIAL = 1000
LEGACY_STAKE = 5
MICRO = 1_000_000
POLICY = ExecutionPolicy()
MAX_SIGNAL_AGE = 3.0
RECHECK_INTERVAL = .20
EXECUTION_VERSION = "bounded-recheck-public-book-v3"
EXPECTED_ERRORS = (ValueError, TypeError, KeyError, ArithmeticError, OSError, httpx.HTTPError)


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def cents(price):
    return f"{price * 100:.2f}".rstrip("0").rstrip(".") + "¢"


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
    def __init__(self, db, source, campaign, exchange, clock=time.time, *, settings_path=None):
        self.db, self.source, self.exchange, self.clock = db, source, exchange, clock
        self.settings_path = settings_path
        self.settings_error = None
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
            CREATE TABLE IF NOT EXISTS observer_settings (
                id INTEGER PRIMARY KEY CHECK(id=1),limit_micros INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS observer_budgets (
                round_id TEXT PRIMARY KEY,budget_micros INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS quote_watch (
                round_id TEXT PRIMARY KEY, detected_at REAL NOT NULL, checked_at REAL,
                checks INTEGER NOT NULL DEFAULT 0, first_ask REAL, last_ask REAL,
                source_ms REAL, received_ms REAL, origin TEXT, price_cap REAL, issue TEXT);
            CREATE TABLE IF NOT EXISTS observer_orders (
                round_id TEXT NOT NULL, number INTEGER NOT NULL CHECK(number IN (1,2)),
                submitted REAL NOT NULL, due REAL NOT NULL, deadline REAL NOT NULL,
                terms TEXT NOT NULL, submission_book TEXT NOT NULL, arrival_book TEXT, fill TEXT,
                PRIMARY KEY(round_id,number));
        """)
        with db:
            db.execute("INSERT OR IGNORE INTO run VALUES(1,?,?,?,?,0)",
                       (STRATEGY, self.campaign, campaign["start_at"], clock()))
        run = db.execute("SELECT * FROM run").fetchone()
        if (run["strategy"], run["source_id"], run["source_start"]) != (
                STRATEGY, self.campaign, campaign["start_at"]):
            raise ValueError("观察组账本已绑定其他实验")
        with db:
            db.execute("INSERT OR IGNORE INTO observer_settings VALUES(1,?)", (int(DEFAULT_LIMIT*MICRO),))
            self.limit_micros = db.execute("SELECT limit_micros FROM observer_settings WHERE id=1").fetchone()[0]
            # Recover the amount actually submitted, or the old $5 rule for unsubmitted historical signals.
            db.execute("""INSERT OR IGNORE INTO observer_budgets SELECT round_id,coalesce(
                cast(round(json_extract(terms,'$.amount')*1000000) AS INTEGER),?) FROM observations""",
                (LEGACY_STAKE*MICRO,))
        self.control = PriceControl(db, source, clock())
        self.start = run["start_at"]
        self.source_read_at = None

    def set_paper_limit(self, value):
        micros = int(parse_paper_limit(value)*MICRO)
        if micros != self.limit_micros:
            with self.db:
                self.db.execute("UPDATE observer_settings SET limit_micros=? WHERE id=1", (micros,))
            self.limit_micros = micros

    def refresh_limit(self):
        if self.settings_path is None:
            return
        try:
            self.set_paper_limit(read_paper_limit(self.settings_path))
            self.settings_error = None
        except (ValueError,OSError,ArithmeticError):
            self.settings_error = "模拟额度读取失败，沿用最近有效设置"

    def capture(self):
        cursor = self.db.execute("SELECT cursor FROM run").fetchone()[0]
        rows = self.source.execute("""
            SELECT rowid AS seq,round_id,decision_at,ends_at,side,snapshot_id,signal_family,provenance_json,quote_cost
            FROM kelly_probability_observations WHERE rowid>? ORDER BY rowid LIMIT 128
        """, (cursor,)).fetchall()
        self.source_read_at = self.clock()
        if not rows:
            return
        with self.db:
            for row in rows:
                if row["decision_at"] >= self.start and row["signal_family"] == "MAIN":
                    inserted = self.db.execute("""INSERT OR IGNORE INTO observations
                        (round_id,decision_at,ends_at,side,snapshot_id,raw) VALUES(?,?,?,?,?,?)""",
                        tuple(row[k] for k in ("round_id", "decision_at", "ends_at", "side",
                                               "snapshot_id", "provenance_json")))
                    if inserted.rowcount:
                        self.control.capture(row, self.limit_micros, self.source_read_at)
                        self.db.execute("INSERT INTO observer_budgets VALUES(?,?)",
                                        (row["round_id"], self.limit_micros))
                        self.db.execute("INSERT INTO quote_watch(round_id,detected_at) VALUES(?,?)",
                                        (row["round_id"], self.source_read_at))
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
                   coalesce(sum(fees),0) fees,
                   coalesce(sum(coalesce(cast(round(json_extract(terms,'$.amount')*1000000) AS INTEGER),
                                         budget_micros)) FILTER(WHERE state='PENDING'),0) reserved
            FROM observations LEFT JOIN observer_budgets USING(round_id)""").fetchone()
        data = dict(sums)
        repeats = self.db.execute("SELECT count(*) FROM observer_orders WHERE number=2").fetchone()[0]
        # First attempts that definitely bought zero can also be waiting for a fresh retry.
        retrying = self.db.execute("SELECT count(*) FROM observations WHERE state='RECHECK'").fetchone()[0]
        data["attempts"] += repeats
        data["reorders"] = repeats
        data["unfilled"] += repeats + retrying
        for name in ("pnl", "fees", "open_cost", "reserved"):
            data[name] /= MICRO
        data["available"] = round(INITIAL + data["pnl"] - data["open_cost"] - data["reserved"], 6)
        return data

    def finish(self, row, state, reason):
        with self.db:
            self.db.execute("UPDATE observations SET state=?,reason=? WHERE round_id=? AND state=?",
                            (state, reason, row["round_id"], row["state"]))

            self.control.close_observation(row["round_id"], state, reason)

    @staticmethod
    def book_evidence(book):
        return {**{k: book[k] for k in ("token_id", "condition_id", "source_ms", "received_ms", "tick_size",
                                        "best_bid", "best_ask", "asks")},
                "source": book.get("source", "clob-rest")}

    def watch(self, row):
        return self.db.execute("SELECT * FROM quote_watch WHERE round_id=?", (row["round_id"],)).fetchone()

    def end_watch(self, row, reason, state="SKIPPED"):
        if row["state"] == "RECHECK":
            arrival = json.loads(row["arrival_book"])
            limit = json.loads(row["terms"])["limit"]
            first = f"首单到达卖一 {cents(arrival['best_ask'])}，限价 {cents(limit)}"
            return self.finish(row, "UNFILLED", f"{first} · {reason}")
        return self.finish(row, state, reason)

    def expire(self, row, watch, now):
        detail = watch["issue"] if watch else None
        if watch and watch["checks"]:
            detail = (f"{detail or '等待新报价'} · 原限价 {cents(watch['price_cap'])}，"
                      f"末次卖一 {cents(watch['last_ask'])}，已查 {watch['checks']} 次")
        age = max(0., now - row["decision_at"])
        if not detail:
            detail = "取得盘口时信号已过期" if watch and watch["checked_at"] is not None else "发现时信号已过期"
        state = "NO_EVIDENCE" if watch and watch["issue"] and not watch["checks"] else "SKIPPED"
        self.end_watch(row, f"{detail} · 窗口已结束（信号发出后 {age:.2f} 秒）", state)

    def wait_for_quote(self, row, issue):
        # A valid previous price is better evidence than a subsequent transport error.
        with self.db:
            self.db.execute("""UPDATE quote_watch SET issue=CASE WHEN checks=0 THEN ? ELSE issue END
                WHERE round_id=?""", (issue, row["round_id"]))
        self.finish(row, row["state"], issue + "，在原窗口内复查")

    def submit(self, row):
        now = self.clock()
        decision = row["decision_at"]
        watch = self.watch(row)
        if not 0 <= now - decision <= MAX_SIGNAL_AGE or now + POLICY.arrival_floor_seconds >= row["ends_at"]:
            return self.expire(row, watch, now)
        if watch and watch["checked_at"] is not None and now - watch["checked_at"] < RECHECK_INTERVAL:
            return
        if row["terms"] is not None:
            amount = json.loads(row["terms"])["amount"]
        else:
            amount = self.db.execute("SELECT budget_micros FROM observer_budgets WHERE round_id=?",
                                     (row["round_id"],)).fetchone()[0] / MICRO
        if self.summary()["available"] < amount:
            return self.end_watch(row, f"模拟账户可用资金不足 ${amount:g}")
        with self.db:
            self.db.execute("UPDATE quote_watch SET checked_at=? WHERE round_id=?", (now, row["round_id"]))
        try:
            raw = json.loads(row["raw"])
            market, sig = MarketRound(**raw["market"]), raw["signal"]
            if (raw["config_id"] != self.campaign or row["side"] not in ("Up", "Down")
                    or market.round_id != row["round_id"] or market.ends_at != row["ends_at"]
                    or sig["side"] != row["side"] or not row["snapshot_id"]):
                return self.end_watch(row, "原信号与市场或实验不匹配", "NO_EVIDENCE")
            token = market.up_token if row["side"] == "Up" else market.down_token
            info, book = self.exchange.entry(market, row["side"], token)
            if not market.condition_id or book.get("condition_id") != market.condition_id:
                return self.wait_for_quote(row, "提交盘口与信号市场不匹配")
            info = checked_info(info)
            if any(float(info[k]) != float(raw[k]) for k in ("fee_rate", "fee_exponent")):
                return self.end_watch(row, "信号与官方费率不一致", "NO_EVIDENCE")
            main = self.config["base_main"]
            score, edge = sig["confidence"], main["min_edge"]
            ceiling = round(min(main["max_entry_price"], max(sig["entry_price"], score - edge)), 4)
            limit = _fee_safe_ceiling(score, edge, ceiling, info)
            if limit is None:
                return self.end_watch(row, "当前价格精度下没有合适限价")
            if watch and watch["price_cap"] is not None:
                limit = min(limit, watch["price_cap"])
            checked = self.clock()
            if checked - decision > MAX_SIGNAL_AGE or checked + POLICY.arrival_floor_seconds >= market.ends_at:
                return self.expire(row, self.watch(row), checked)
            if not fresh_book(book, token, checked):
                return self.wait_for_quote(row, "提交时没有新鲜的官方盘口")
            if watch and watch["received_ms"] is not None and (
                    book["received_ms"] <= watch["received_ms"] or book["source_ms"] < watch["source_ms"]):
                return
            issue = None
            try:
                terms = buy_terms(amount, limit, info, book)
                quote = sweep_book(book, "BUY", terms["limit"], info, notional_budget=terms["notional_budget"])
                if not quote["full"] or not quote["shares"] or score - quote["cash"] / quote["shares"] + 1e-12 < edge:
                    issue = "当前卖盘无法按原信号的含费限价买足"
            except ValueError as exc:
                issue = str(exc)
            with self.db:
                self.db.execute("""UPDATE quote_watch SET checks=checks+1,first_ask=coalesce(first_ask,?),
                    last_ask=?,source_ms=?,received_ms=?,origin=?,price_cap=?,issue=? WHERE round_id=?""",
                    (book["best_ask"], book["best_ask"], book["source_ms"], book["received_ms"],
                     book.get("source", "clob-rest"), limit, issue, row["round_id"]))
            if issue:
                return self.finish(row, row["state"], f"{issue} · 限价 {cents(limit)}，卖一 {cents(book['best_ask'])}，等待复查")
            evidence = encode(self.book_evidence(book))
        except EXPECTED_ERRORS as exc:
            return self.wait_for_quote(row, quote_issue(exc))
        submitted = self.clock()
        due = submitted + POLICY.arrival_floor_seconds
        if submitted - decision > MAX_SIGNAL_AGE or due >= market.ends_at:
            return self.expire(row, self.watch(row), submitted)
        deadline = min(due + POLICY.max_poll_lateness_seconds, market.ends_at)
        number = 2 if row["state"] == "RECHECK" else 1
        with self.db:
            order = self.db.execute("""UPDATE observations SET state='PENDING', reason=?,
                submitted=?,due=?,deadline=?,token=?,terms=?,submission_book=?,arrival_book=NULL,fill=NULL
                WHERE round_id=? AND state=?""",
                (f"第 {number} 笔模拟委托，等待到达盘口", submitted, due, deadline, token, encode(terms),
                 evidence, row["round_id"], row["state"]))
            if order.rowcount:
                if number == 1:
                    self.control.submit(row["round_id"], terms, book, edge, submitted)
                self.db.execute("INSERT INTO observer_orders VALUES(?,?,?,?,?,?,?,NULL,NULL)",
                    (row["round_id"], number, submitted, due, deadline, encode(terms), evidence))

    def match(self, row):
        now = self.clock()
        if now < row["due"]:
            return
        if now > row["deadline"] or now >= row["ends_at"]:
            reason = "到达窗口内没有取得可验证的官方盘口"
            if row["reason"].startswith("到达盘口 · "):
                reason += " · " + row["reason"].removeprefix("到达盘口 · ")
            return self.finish(row, "NO_EVIDENCE", reason)
        try:
            book = self.exchange.rest_book(row["token"])
            received = book["received_ms"] / 1000
            terms = json.loads(row["terms"])
            # The original source market also identifies pending orders from before the reader upgrade.
            condition = json.loads(row["raw"])["market"]["condition_id"]
            if not condition or book.get("condition_id") != condition:
                raise ValueError("模拟盘口与信号市场不匹配")
            if (str(book["tick_size"]) != str(terms["info"]["tick_size"])
                    or book["min_order_size"] != terms["minimum_shares"]):
                raise ValueError("模拟盘口的交易规则已变化")
            if (not fresh_book(book, row["token"], self.clock())
                    or not row["due"] <= received <= row["deadline"] or received >= row["ends_at"]
                    or book["source_ms"] < json.loads(row["submission_book"])["source_ms"]):
                return  # Retry only inside the original arrival window.
            fill = sweep_book(book, "BUY", terms["limit"], terms["info"],
                              notional_budget=terms["notional_budget"], fraction=POLICY.depth_fraction)
            cost, fees, qty = (round(fill[k] * MICRO) for k in ("cash", "fee", "shares"))
            if not (0 <= fees <= cost <= round(terms["amount"] * MICRO)) or (qty > 0 and cost <= 0):
                return self.finish(row, "NO_EVIDENCE", "成交费用与预算无法核对")
            evidence = encode(self.book_evidence(book))
        except EXPECTED_ERRORS as exc:
            reason = "到达盘口 · " + quote_issue(exc)
            if reason != row["reason"]:
                self.finish(row, "PENDING", reason)
            return
        order = self.db.execute("SELECT max(number) FROM observer_orders WHERE round_id=?",
                                (row["round_id"],)).fetchone()[0]
        now = self.clock()
        if qty:
            state, reason = "OPEN", "已买入，等官方结算" if fill["full"] else "部分买入，等官方结算"
        else:
            may_retry = (order == 1 and self.watch(row) is not None
                         and now < row["decision_at"] + MAX_SIGNAL_AGE
                         and now + POLICY.arrival_floor_seconds < row["ends_at"])
            state = "RECHECK" if may_retry else "UNFILLED"
            reason = (f"第 {order or 1} 单到达时限价内无份额 · 限价 {cents(terms['limit'])}，"
                      f"卖一 {cents(book['best_ask'])}，用时 {received - row['submitted']:.2f} 秒")
            if may_retry:
                reason += "，等待原限价内的新报价"
        with self.db:
            self.db.execute("""UPDATE observations SET state=?,reason=?,cost=?,fees=?,quantity=?,
                arrival_book=?,fill=? WHERE round_id=? AND state='PENDING'""",
                (state, reason, cost, fees, qty, evidence, encode(fill), row["round_id"]))
            if order == 1:
                self.control.match(row["round_id"], book)
            if order is not None:
                self.db.execute("UPDATE observer_orders SET arrival_book=?,fill=? WHERE round_id=? AND number=?",
                                (evidence, encode(fill), row["round_id"], order))
            if state == "RECHECK":
                self.db.execute("""UPDATE quote_watch SET received_ms=?,source_ms=?,checked_at=?,
                    issue='首单未成交，等待原限价内的新报价' WHERE round_id=?""",
                    (book["received_ms"], book["source_ms"], now, row["round_id"]))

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
                self.control.settle(row["round_id"], when, label["outcome"] == row["side"])

    def step(self):
        self.refresh_limit()
        for row in self.db.execute("SELECT * FROM observations WHERE state='PENDING' ORDER BY due").fetchall():
            self.match(row)
        self.capture()
        for row in self.db.execute("""SELECT * FROM observations WHERE state IN ('SEEN','RECHECK')
                                      ORDER BY decision_at""").fetchall():
            self.submit(row)
        self.settle()

    def snapshot(self, error=None):
        latest = []
        for row in self.db.execute("""SELECT o.round_id,side,decision_at,state,reason,cost,fees,quantity,
            payout,settled,outcome,detected_at,checks,first_ask,last_ask,
            coalesce(price_cap,json_extract(terms,'$.limit')) price_cap,origin,submitted,
            b.budget_micros/1000000.0 AS limit_usd,
            json_extract(arrival_book,'$.best_ask') arrival_ask,
            json_extract(arrival_book,'$.received_ms') / 1000.0 - submitted arrival_seconds
            FROM observations o LEFT JOIN quote_watch USING(round_id) LEFT JOIN observer_budgets b USING(round_id)
            ORDER BY decision_at DESC,o.round_id DESC LIMIT 30"""):
            details = dict(row)
            for k in ("cost", "fees", "quantity", "payout"):
                details[k] /= MICRO
            details["price"] = (row["cost"] - row["fees"]) / row["quantity"] if row["quantity"] else None
            details["pnl"] = (row["payout"] - row["cost"]) / MICRO if row["settled"] is not None else None
            if (row["detected_at"] is None and row["state"] == "UNFILLED"
                    and all(row[k] is not None for k in ("price_cap", "arrival_ask", "arrival_seconds"))):
                details["reason"] += (f" · 限价 {cents(row['price_cap'])}，到达卖一 {cents(row['arrival_ask'])}，"
                                      f"用时 {row['arrival_seconds']:.2f} 秒")
            latest.append(details)
        return {"strategy_id": STRATEGY, "mode": "PAPER_ONLY", "source_id": self.campaign,
                "start_at": self.start, "as_of": self.clock(), "source_read_at": self.source_read_at,
                "initial": INITIAL, "stake": self.limit_micros / MICRO, "error": error or self.settings_error,
                "settings": {"limit_usd": self.limit_micros / MICRO}, "summary": self.summary(), "recent": latest,
                "execution_version": EXECUTION_VERSION, "price_control": self.control.snapshot()}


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
    parser.add_argument("--market", type=Path, default=Path("/market"))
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
        exchange = KellyPublicExchange(settings)
        stack.callback(exchange.close)
        feed = r1.r1_trial_feed(args.market, exchange)
        stack.callback(feed.close)
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=2, thread_name_prefix="observer-quotes"))
        quotes = ObserverQuotes(exchange, feed, pool)
        feed.start()
        observer = Observer(db, source, campaign, quotes, settings_path=args.public / "settings.json")
        next_export = 0
        while not stop.is_set():
            error = None
            try:
                quotes.maintain()
                observer.step()
            except sqlite3.OperationalError:
                logging.exception("Observer database unavailable")
                error = "信号或观察账本暂不可读，正在重试"
            if time.monotonic() >= next_export:
                publish(args.public, {**observer.snapshot(error), "quote_feed": quotes.status()})
                next_export = time.monotonic() + 2
            stop.wait(1 if error else .12)


if __name__ == "__main__":
    main()
