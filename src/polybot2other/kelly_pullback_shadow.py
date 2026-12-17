"""Paired, prospective Paper portfolios at the first executable spot-confirmed pullback."""

import json
import math
import sqlite3
import statistics
import threading
from dataclasses import asdict
from pathlib import Path

from .kelly_entry import POLICY as ENTRY_POLICY
from .kelly_model import OFFICIAL_SOURCE, POLICY, _validation, _wilson_lower, price_probability
from .main_r1_execution import _fee_safe_ceiling
from .paper_execution import buy_terms, sweep_book

VERSION = "kelly-pullback-reprice-paired-v1"
MICRO = 1_000_000
INITIAL = 1000 * MICRO
MAX_BUDGET = 5.0
ARMS = {"original": "首报概率", "repriced": "到价重估"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS run(id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL, started REAL NOT NULL);
CREATE TABLE IF NOT EXISTS candidates(
 rid TEXT PRIMARY KEY, side TEXT NOT NULL, cond TEXT NOT NULL, token TEXT NOT NULL,
 at REAL NOT NULL, recorded REAL NOT NULL, ends REAL NOT NULL, arrival REAL NOT NULL,
 snapshot TEXT NOT NULL, mid REAL NOT NULL, origin_est REAL NOT NULL, forecast TEXT NOT NULL,
 state TEXT NOT NULL, outcome TEXT, label_at REAL, arrival_snapshot TEXT);
CREATE INDEX IF NOT EXISTS shadow_pending ON candidates(state, arrival);
CREATE TABLE IF NOT EXISTS arms(
 rid TEXT NOT NULL REFERENCES candidates(rid), arm TEXT NOT NULL, budget INTEGER NOT NULL,
 terms TEXT, reason TEXT NOT NULL, cost INTEGER NOT NULL DEFAULT 0, qty INTEGER NOT NULL DEFAULT 0,
 fee INTEGER NOT NULL DEFAULT 0, fill TEXT, PRIMARY KEY(rid,arm));
"""


def encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, ensure_ascii=False, separators=(",", ":"))


def estimate(rows, mid):
    """Same-side trigger-mid residuals with conservative block/Wilson bounds and saved predictions."""
    wins = sum(r["side"] == r["outcome"] for r in rows)
    blocks, validation_rows = {}, []
    for row in rows:
        block = int(row["at"] // POLICY["block_seconds"])
        won = int(row["side"] == row["outcome"])
        blocks.setdefault(block, []).append(won - row["mid"])
        prior = json.loads(row["forecast"])["p_est"]
        if prior is not None:
            # Evidence uses the point estimate. Its trading lower bound is intentionally discounted.
            validation_rows.append((prior, row["origin_est"], won, block, row["mid"], row["origin_est"]))
    validation = _validation(validation_rows)
    count = len(rows)
    sufficient = (count >= POLICY["min_training_markets"] and len(blocks) >= POLICY["min_training_blocks"]
                  and rows[-1]["at"] - rows[0]["at"] >= POLICY["min_training_span_seconds"])
    est = lower = None
    if sufficient:
        historical_mid = statistics.mean(r["mid"] for r in rows)
        rate = (wins + 1) / (count + 2)
        est = price_probability(mid, historical_mid, rate)
        residuals = [statistics.mean(v) for v in blocks.values()]
        margin = POLICY["block_error_multiple"] * statistics.stdev(residuals) / math.sqrt(len(blocks))
        lower = max(0., min(est - margin, price_probability(mid, historical_mid, _wilson_lower(wins, count))))
    ready = sufficient and validation["passed"]
    reason = ("同方向有效回调仍在积累官方结果" if not sufficient else
              "等待同方向回调的前向验证" if not validation["sufficient"] else
              "回调概率尚未通过误差或校准门槛" if not ready else "同方向回调概率已通过前向验证")
    return dict(training_markets=count, training_blocks=len(blocks), validation_markets=validation["markets"],
                validation=validation, p_est=est, p_conservative=lower, ready=ready, reason=reason)


class PullbackShadow:
    def __init__(self, path, *, started_at, min_edge, policy):
        path = Path(path).absolute()
        if any(p.is_symlink() for p in (path, *path.parents)) or (
            path.exists() and (not path.is_file() or path.stat().st_nlink != 1)
        ):
            raise ValueError("回调模拟需要独立的常规账本文件")
        self.lock = threading.RLock()
        self.policy, self.edge = policy, min_edge
        config = encode(dict(version=VERSION, execution=asdict(policy), calibration=POLICY,
                             min_edge=min_edge, max_budget=MAX_BUDGET, initial=INITIAL))
        self.db = sqlite3.connect(path, timeout=5, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        try:
            tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables and ("run" not in tables or self.db.execute(
                "SELECT 1 FROM run WHERE id=1 AND config=?", (config,)
            ).fetchone() is None):
                raise ValueError("回调模拟账本身份或规则不一致")
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA foreign_keys=ON")
            with self.db:
                self.db.executescript(SCHEMA)
                self.db.execute("INSERT OR IGNORE INTO run VALUES(1,?,?)", (config, started_at))
                self.start = self.db.execute("SELECT started FROM run WHERE id=1").fetchone()[0]
        except BaseException:
            self.close()
            raise

    def close(self):
        with self.lock:
            self.db.close()

    def _funds(self, arm):
        n = self.db.execute("""SELECT coalesce(sum(
            CASE WHEN c.state IN ('PENDING','NO_EVIDENCE') AND a.terms IS NOT NULL THEN -a.budget
                 WHEN c.state='VERIFIED' THEN (CASE WHEN c.side=c.outcome THEN a.qty ELSE 0 END)-a.cost
                 ELSE 0 END),0)
            FROM arms a JOIN candidates c USING(rid) WHERE a.arm=?""", (arm,)).fetchone()[0]
        return INITIAL + n

    def capture(self, frame, info, opportunity, now):
        if opportunity.get("entry_policy") != ENTRY_POLICY:
            return
        at, rid, side = opportunity["decision_at"], opportunity["round_id"], opportunity["side"]
        if at < self.start or now < at or side not in ("Up", "Down"):
            return
        market = frame.market
        if (not market or market.round_id != rid or frame.observed_at != at or frame.error
                or opportunity["snapshot_id"] != frame.snapshot_id or frame.quote_error(side, at)):
            return
        book = frame.quotes[side]
        token = market.up_token if side == "Up" else market.down_token
        if book.get("condition_id") and book["condition_id"] != market.condition_id:
            return
        mid = (book["best_bid"] + book["best_ask"]) / 2
        probability = opportunity["probability"]
        origin_lower, origin_est = probability["p_conservative"], probability["p_est"]
        with self.lock, self.db:
            if self.db.execute("SELECT 1 FROM candidates WHERE rid=?", (rid,)).fetchone():
                return
            history = self.db.execute("""SELECT * FROM candidates WHERE side=? AND at>=? AND at<?
                    AND recorded-at<=? AND recorded<ends AND recorded<? AND ends<? AND label_at<? ORDER BY at,rid""",
                    (side, at-POLICY["window_seconds"], at, self.policy.max_poll_lateness_seconds, at, at, at)).fetchall()
            pred = estimate(history, mid)
            pred.update(round_id=rid, side=side, at=at, mid=mid, cost=opportunity["quote_cost"], origin_p=origin_lower,
                        origin_est=origin_est, origin_at=opportunity["origin_decision_at"], time_left=market.ends_at-at,
                        reference_move_bps=opportunity["signal"].get("move_bps"), bid=book["best_bid"], ask=book["best_ask"])
            arrival = now + self.policy.arrival_floor_seconds
            timely = now-at <= self.policy.max_poll_lateness_seconds and arrival < market.ends_at
            state = ("NO_EVIDENCE" if not timely else "PENDING" if pred["ready"] else "LEARNING")
            self.db.execute("""INSERT INTO candidates(rid,side,cond,token,at,recorded,ends,arrival,
                snapshot,mid,origin_est,forecast,state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (rid, side, market.condition_id, token, at, now, market.ends_at, arrival, frame.snapshot_id,
                 mid, origin_est, encode(pred), state))
            if state != "PENDING":
                return
            amount = min(MAX_BUDGET, opportunity["paper_limit"], opportunity["visible_budget"],
                         *(self._funds(arm)/MICRO for arm in ARMS))
            planned = False
            for arm, p in (("original", origin_lower), ("repriced", pred["p_conservative"])):
                limit = _fee_safe_ceiling(p, self.edge, opportunity["ceiling"], info)
                terms, reason = None, "保守胜率未覆盖含费买价与最小优势"
                if amount <= 0:
                    reason = "同额对照可用资金不足"
                elif limit is not None:
                    try:
                        candidate = buy_terms(amount, limit, info, book)
                        quote = sweep_book(book, "BUY", limit, info, notional_budget=candidate["notional_budget"])
                        if quote["full"] and quote["shares"] and p-quote["cash"]/quote["shares"]+1e-12 >= self.edge:
                            terms, reason = encode(candidate), "等待到达盘口"
                    except ValueError as exc:
                        # The frozen execution engine reports quote and data failures with the
                        # same exception type. Only documented price/size constraints prove a skip.
                        if not str(exc).startswith(("提交前盘口已超过策略限价", "预算 $", "提交前真实卖盘深度不足本笔预算",
                                                    "扣除费用预留后不足 $1")):
                            raise
                        reason = str(exc)
                self.db.execute("INSERT INTO arms(rid,arm,budget,terms,reason) VALUES(?,?,?,?,?)",
                                (rid, arm, round(amount*MICRO), terms, reason))
                planned |= terms is not None
            if not planned:
                self.db.execute("UPDATE candidates SET state='VERIFIED' WHERE rid=?", (rid,))

    def poll(self, frame, now, request_book=None):
        with self.lock, self.db:
            for row in self.db.execute("SELECT * FROM candidates WHERE state='PENDING' AND arrival<=?", (now,)).fetchall():
                rid, side, arrival = row["rid"], row["side"], row["arrival"]
                if now > arrival+self.policy.max_poll_lateness_seconds or now >= row["ends"]:
                    self.db.execute("UPDATE candidates SET state='NO_EVIDENCE' WHERE rid=?", (rid,))
                    continue
                if (not frame or not frame.market or frame.market.round_id != rid
                        or frame.market.condition_id != row["cond"]):
                    continue
                book = frame.quotes.get(side, {})
                orders = self.db.execute("SELECT * FROM arms WHERE rid=? AND terms IS NOT NULL", (rid,)).fetchall()
                plans = [(order, json.loads(order["terms"])) for order in orders]
                if (frame.error or not arrival <= frame.observed_at <= now or frame.snapshot_id == row["snapshot"]
                        or frame.quote_error(side, now) or book.get("condition_id", row["cond"]) != row["cond"]
                        or book["token_id"] != row["token"] or min(book["received_ms"], book["source_ms"]) < arrival*1000
                        or any(str(book.get("tick_size")) != str(t["info"]["tick_size"])
                               or book.get("min_order_size") != t["minimum_shares"] for _,t in plans)):
                    if request_book:
                        request_book(frame.market, side, min(row["ends"], arrival+self.policy.max_poll_lateness_seconds))
                    continue
                fills = []
                for order, terms in plans:
                    fill = sweep_book(book, "BUY", terms["limit"], terms["info"],
                                      notional_budget=terms["notional_budget"], fraction=self.policy.depth_fraction)
                    qty, cash, fee = (round(fill[k]*MICRO) for k in ("shares","cash","fee"))
                    if not 0 <= fee <= cash <= order["budget"] or (qty > 0 and not cash):
                        break
                    fills.append((qty, cash, fee, encode(fill), "已模拟成交" if qty else "到达限价内无成交",
                                  rid, order["arm"]))
                else:
                    self.db.executemany("UPDATE arms SET qty=?,cost=?,fee=?,fill=?,reason=? WHERE rid=? AND arm=?", fills)
                    self.db.execute("UPDATE candidates SET state='VERIFIED',arrival_snapshot=? WHERE rid=?",
                                    (encode(dict(id=frame.snapshot_id, observed_at=frame.observed_at,
                                                 source_ms=book["source_ms"], received_ms=book["received_ms"])), rid))

    def pending_labels(self, now):
        with self.lock:
            return [r[0] for r in self.db.execute("SELECT rid FROM candidates WHERE outcome IS NULL AND ends<=?", (now,))]

    def settle(self, round_id, outcome, observed_at, source):
        if source != OFFICIAL_SOURCE or outcome not in ("Up", "Down") or not math.isfinite(observed_at):
            raise ValueError("回调模拟需要有效的官方结算结果")
        with self.lock, self.db:
            row = self.db.execute("SELECT * FROM candidates WHERE rid=?", (round_id,)).fetchone()
            if row is None:
                return
            if observed_at < row["ends"] or row["outcome"] not in (None, outcome):
                raise ValueError("回调市场结算结果或时间不一致")
            self.db.execute("UPDATE candidates SET outcome=?,label_at=? WHERE rid=? AND outcome IS NULL",
                            (outcome, observed_at, round_id))

    def snapshot(self):
        with self.lock:
            counts = dict(self.db.execute("SELECT state,count(*) FROM candidates GROUP BY state"))
            latest = self.db.execute("SELECT forecast FROM candidates ORDER BY at DESC,rid DESC LIMIT 1").fetchone()
            labeled, comparable = self.db.execute("""SELECT count(*),count(CASE WHEN state='VERIFIED' THEN 1 END)
                FROM candidates WHERE outcome IS NOT NULL""").fetchone()
            arms = []
            for arm,label in ARMS.items():
                settled = self.db.execute("""SELECT c.label_at,
                    (CASE WHEN c.side=c.outcome THEN a.qty ELSE 0 END)-a.cost AS pnl,a.fee
                    FROM arms a JOIN candidates c USING(rid) WHERE c.state='VERIFIED' AND c.outcome IS NOT NULL
                    AND a.arm=? AND a.qty>0 ORDER BY c.label_at,c.rid""", (arm,)).fetchall()
                pnl, peak, drawdown = 0, 0, 0
                changes = {}
                for row in settled:
                    changes[row["label_at"]] = changes.get(row["label_at"],0) + row["pnl"]
                for change in changes.values():
                    pnl += change
                    peak = max(peak,pnl)
                    drawdown = max(drawdown,peak-pnl)
                wins = sum(r["pnl"]>0 for r in settled)
                unknown = self.db.execute("""SELECT coalesce(sum(a.budget),0) FROM arms a JOIN candidates c USING(rid)
                    WHERE a.arm=? AND a.terms IS NOT NULL AND c.state='NO_EVIDENCE'""", (arm,)).fetchone()[0]
                arms.append(dict(key=arm,label=label,initial_balance=INITIAL/MICRO,cash_balance=self._funds(arm)/MICRO,
                                 settled_trades=len(settled),wins=wins,win_rate=100*wins/len(settled) if settled else None,
                                 realized_pnl=pnl/MICRO,max_drawdown=drawdown/MICRO,unknown_reserved=unknown/MICRO,
                                 fees=sum(r["fee"] for r in settled)/MICRO))
            return dict(mode="PAPER_ONLY", version=VERSION, start_at=self.start, max_budget=MAX_BUDGET,
                        initial_balance=INITIAL/MICRO, candidates=sum(counts.values()), labeled=labeled,
                        comparable=comparable, no_evidence=counts.get("NO_EVIDENCE",0), learning=counts.get("LEARNING",0),
                        rows=arms, latest=json.loads(latest[0]) if latest else None)
