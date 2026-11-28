"""Forward-only, price-calibrated comparison using the raw observer's book evidence."""

from __future__ import annotations

import json
import math

from .main_r1_execution import _fee_safe_ceiling
from .paper_execution import ExecutionPolicy, buy_terms, sweep_book

INITIAL = 1_000_000_000
MICRO = 1_000_000
WEEK = 7 * 86400
Z = 1.644853626951
MIN_TRAIN = 60
MIN_VALIDATE = 30
VERSION = "KELLY_OBSERVER_CALIBRATED_LIMIT_V1"
DEPTH = ExecutionPolicy().depth_fraction

SCHEMA = """
CREATE TABLE IF NOT EXISTS price_control_run (
    id INTEGER PRIMARY KEY CHECK(id=1), version TEXT NOT NULL, started REAL NOT NULL, calibration TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS price_control (
    round_id TEXT PRIMARY KEY, detector_at REAL NOT NULL, prediction TEXT NOT NULL,
    state TEXT NOT NULL, reason TEXT NOT NULL, budget INTEGER NOT NULL,
    price_limit REAL, terms TEXT, submitted REAL, fill TEXT, qty INTEGER NOT NULL DEFAULT 0,
    cost INTEGER NOT NULL DEFAULT 0, fee INTEGER NOT NULL DEFAULT 0,
    settled REAL, payout INTEGER NOT NULL DEFAULT 0);
"""


def clip(x):
    return min(1.0, max(0.0, x))


def fit(samples, at):
    """Correct MAIN score bias using only completed original observer fills available at decision."""
    blocks = {}
    wins = count = 0
    residual = 0.0
    first, last = at, 0
    for decision, settled, score, won in samples:
        if not at - WEEK <= decision < settled < at:
            continue
        block = int(decision // 3600)
        size, total = blocks.get(block, (0, 0.0))
        error = won - score
        blocks[block] = (size + 1, total + error)
        wins += won
        count += 1
        residual += error
        first, last = min(first, decision), max(last, decision)
    out = {"n": count, "wins": wins, "blocks": len(blocks), "ready": False}
    if count < MIN_TRAIN or len(blocks) < 12 or last - first < 86400:
        return out
    bias = residual / count
    # One-hour clusters discount bursts of correlated fills. A Wilson-derived
    # floor also discounts a small or homogeneous historical sample.
    variance = sum((total - size * bias) ** 2 for size, total in blocks.values())
    cluster_margin = Z * math.sqrt(variance * len(blocks) / (len(blocks) - 1)) / count
    rate = wins / count
    adjustment = Z * Z / count
    wilson = (rate + adjustment / 2 - Z * math.sqrt((rate * (1 - rate) + adjustment / 4) / count)) / (
        1 + adjustment
    )
    return {**out, "ready": True, "bias": bias, "margin": max(cluster_margin, rate - wilson)}


def evaluate(samples, at, score):
    training = fit(samples, at)
    result = {
        **training,
        "ready": False,
        "p": None,
        "lower": None,
        "score": score,
        "validation_n": 0,
        "validation_blocks": 0,
        "brier": None,
        "raw_brier": None,
    }
    if not training["ready"]:
        return {**result, "reason": "等待同来源已成交样本满 60 场、12 个小时段并跨越 24 小时"}
    estimate = clip(score + training["bias"])
    result.update(p=estimate, lower=clip(estimate - training["margin"]))
    predicted_loss = raw_loss = 0.0
    blocks = set()
    # The latest 60 labeled fills form chronological validation. At each prior
    # decision re-fit on labels that had already arrived, excluding the decision itself.
    for decision, settled, raw_score, won in reversed(samples):
        if not at - WEEK <= decision < settled < at:
            continue
        past = fit(samples, decision)
        if not past["ready"]:
            continue
        predicted_loss += (clip(raw_score + past["bias"]) - won) ** 2
        raw_loss += (raw_score - won) ** 2
        result["validation_n"] += 1
        blocks.add(int(decision // 3600))
        if result["validation_n"] == 60:
            break
    n = result["validation_n"]
    result["validation_blocks"] = len(blocks)
    if n:
        result.update(brier=predicted_loss / n, raw_brier=raw_loss / n)
    if n < MIN_VALIDATE or len(blocks) < 8:
        return {**result, "reason": "等待逐时向前验证满 30 个已结算场次、覆盖 8 个小时段"}
    if predicted_loss > raw_loss:
        return {**result, "reason": "过去成交的逐时验证误差高于原始分数"}
    return {**result, "ready": True, "reason": "校准通过，等待原信号首次有效委托及含费限价"}


class PriceControl:
    """Uses separate accounting rows. Decision, fill and payoff share the source transaction."""

    def __init__(self, db, now):
        self.db = db
        db.executescript(SCHEMA)
        with db:
            if not db.execute("SELECT 1 FROM price_control_run WHERE id=1").fetchone():
                seed = evaluate(self.samples(now), now, 0.5)
                for key in ("score", "p", "lower"):
                    seed.pop(key)
                db.execute("INSERT INTO price_control_run VALUES(1,?,?,?)", (VERSION, now, json.dumps(seed)))
        version, self.start = db.execute("SELECT version,started FROM price_control_run").fetchone()
        if version != VERSION:
            raise ValueError("校准限价账本版本不匹配")

    def samples(self, at):
        return self.db.execute(
            """SELECT decision_at,settled,json_extract(raw,'$.signal.confidence'),side=outcome
               FROM observations WHERE state='SETTLED' AND quantity>0 AND outcome IN ('Up','Down')
                 AND settled < ? AND decision_at >= ? AND settled >= ends_at
                 AND json_extract(raw,'$.signal.confidence') BETWEEN 0 AND 1 ORDER BY decision_at,round_id""",
            (at, at - 2 * WEEK),
        ).fetchall()

    def capture(self, row, budget, now):
        if row["decision_at"] < self.start:
            return
        try:
            score = json.loads(row["provenance_json"])["signal"]["confidence"]
        except (TypeError, ValueError, KeyError):
            score = None
        if not isinstance(score, (int, float)) or isinstance(score, bool) or not 0 <= score <= 1:
            prediction = {"ready": False, "reason": "原始分数无效"}
        else:
            prediction = evaluate(self.samples(row["decision_at"]), row["decision_at"], score)
        self.db.execute(
            "INSERT OR IGNORE INTO price_control(round_id,detector_at,prediction,state,reason,budget) "
            "VALUES(?,?,?,?,?,?)",
            (
                row["round_id"],
                now,
                json.dumps(prediction, allow_nan=False),
                "WAIT" if prediction["ready"] else "SKIP",
                prediction["reason"],
                budget,
            ),
        )

    def funds(self):
        delta = self.db.execute("""SELECT coalesce(sum(payout-cost-CASE WHEN state='PENDING'
                                   THEN budget ELSE 0 END),0) FROM price_control""").fetchone()[0]
        return INITIAL + delta

    def submit(self, rid, original, book, edge, now):
        row = self.db.execute(
            "SELECT * FROM price_control WHERE round_id=? AND state='WAIT'", (rid,)
        ).fetchone()
        if not row:
            return
        prediction = json.loads(row["prediction"])
        lower, info = prediction["lower"], original["info"]
        limit = _fee_safe_ceiling(lower, edge, original["limit"], info)
        reason = "保守概率扣除费用和策略优势后没有可买价位"
        terms = None
        if self.funds() < row["budget"]:
            reason = "校准账户可用资金不足"
        elif limit is not None:
            try:
                terms = buy_terms(row["budget"] / MICRO, limit, info, book)
                quoted = sweep_book(
                    book, "BUY", terms["limit"], info, notional_budget=terms["notional_budget"]
                )
                if (
                    not quoted["full"]
                    or not quoted["shares"]
                    or lower - quoted["cash"] / quoted["shares"] + 1e-12 < edge
                ):
                    terms, reason = None, "首次盘口按整笔含费成本计算后优势不足"
            except ValueError as exc:
                terms, reason = None, str(exc)
        self.db.execute(
            """UPDATE price_control SET state=?,reason=?,price_limit=?,terms=?,submitted=?
                           WHERE round_id=? AND state='WAIT'""",
            (
                "PENDING" if terms else "SKIP",
                "等待到达盘口" if terms else reason,
                limit,
                json.dumps(terms) if terms else None,
                now if terms else None,
                rid,
            ),
        )

    def match(self, rid, book):
        row = self.db.execute(
            "SELECT * FROM price_control WHERE round_id=? AND state='PENDING'", (rid,)
        ).fetchone()
        if not row:
            return
        terms = json.loads(row["terms"])
        fill = sweep_book(
            book,
            "BUY",
            terms["limit"],
            terms["info"],
            notional_budget=terms["notional_budget"],
            fraction=DEPTH,
        )
        qty, cost, fee = (round(fill[k] * MICRO) for k in ("shares", "cash", "fee"))
        if not (0 <= fee <= cost <= row["budget"]) or (qty > 0 and cost == 0):
            self.close_observation(rid, "NO_EVIDENCE", "到达盘口的费用与预算无法核对")
            return
        self.db.execute(
            """UPDATE price_control SET state=?,reason=?,qty=?,cost=?,fee=?,fill=? WHERE round_id=?""",
            (
                "OPEN" if qty else "UNFILLED",
                "已模拟成交，等待官方结算" if qty else "到达时限价内没有份额",
                qty,
                cost,
                fee,
                json.dumps(fill, allow_nan=False),
                rid,
            ),
        )

    def close_observation(self, rid, state, reason):
        if state not in ("SKIPPED", "UNFILLED", "NO_EVIDENCE"):
            return
        self.db.execute(
            """UPDATE price_control SET state=?,reason=? WHERE round_id=? AND state IN ('WAIT','PENDING')""",
            ("NO_EVIDENCE" if state == "NO_EVIDENCE" else "SKIP", reason, rid),
        )

    def settle(self, rid, when, won):
        self.db.execute(
            """UPDATE price_control SET state='SETTLED',reason='已按官方结果结算',
                           settled=?,payout=CASE WHEN ? THEN qty ELSE 0 END WHERE round_id=? AND state='OPEN'""",
            (when, won, rid),
        )

    def snapshot(self):
        stats = self.db.execute("""SELECT count(*) signals, count(submitted) attempts,
             count(*) FILTER(WHERE qty>0) fills,count(settled) settled,
             coalesce(sum(payout-cost) FILTER(WHERE state='SETTLED'),0) pnl,
             coalesce(sum(fee),0) fees, coalesce(sum(cost) FILTER(WHERE state='OPEN'),0) open_cost,
             count(*) FILTER(WHERE state='PENDING') pending FROM price_control""").fetchone()
        stats = dict(stats)
        for k in ("pnl", "fees", "open_cost"):
            stats[k] /= MICRO
        stats["available"] = self.funds() / MICRO
        baseline = self.db.execute("""SELECT count(*) AS settled, coalesce(sum(o.payout-o.cost),0)/1000000.0 AS pnl
               FROM observations o JOIN price_control p USING(round_id) WHERE o.state='SETTLED'""").fetchone()
        recent = []
        for row in self.db.execute("""SELECT p.round_id,o.side,o.decision_at,p.state,p.reason,p.price_limit,
                     p.prediction,p.settled,p.qty,p.cost,p.payout FROM price_control p JOIN observations o USING(round_id)
                     ORDER BY o.decision_at DESC LIMIT 12"""):
            item = dict(row)
            item["prediction"] = json.loads(item["prediction"])
            item["pnl"] = (row["payout"] - row["cost"]) / MICRO if row["settled"] else None
            item["cost"] /= MICRO
            item["qty"] /= MICRO
            recent.append(item)
        return {
            "version": VERSION,
            "start_at": self.start,
            "initial": INITIAL / MICRO,
            "summary": stats,
            "paired_baseline": dict(baseline),
            "recent": recent,
            "calibration": recent[0]["prediction"]
            if recent
            else json.loads(
                self.db.execute("SELECT calibration FROM price_control_run WHERE id=1").fetchone()[0]
            ),
        }
