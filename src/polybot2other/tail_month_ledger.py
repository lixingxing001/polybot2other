"""Monthly Paper comparison. Both entry policies have an identical budget per opportunity."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

from .tail_ledger import BOOKING, TailLedger, book_evidence, encode
from .tail_market import (
    BOOK_MAX_AGE_MS,
    EXPOSURE_CAP,
    INITIAL,
    ORDER_LIFE,
    SCALE,
    STAKE,
    cost,
)
from .tail_month_market import SCAN_INTERVAL, month_period, screen_book

STRATEGY = "TAIL_R1_MONTHLY_TOUCH_PAPER_V1"
ARMS = ("single", "split")
MAX_LEGS = 3
SCHEMA = """
CREATE TABLE IF NOT EXISTS hourly(at INTEGER PRIMARY KEY, low REAL NOT NULL, close REAL NOT NULL);
CREATE TABLE IF NOT EXISTS scans(slot INTEGER PRIMARY KEY, at INTEGER NOT NULL, month TEXT NOT NULL,
    reason TEXT NOT NULL, qualified INTEGER NOT NULL, view TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS baskets(day TEXT PRIMARY KEY, month TEXT NOT NULL, slot INTEGER UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS legs(id TEXT PRIMARY KEY REFERENCES rounds(day), day TEXT NOT NULL REFERENCES baskets(day),
    arm TEXT NOT NULL, budget INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS legs_by_day ON legs(day,arm);
CREATE TABLE IF NOT EXISTS peaks(arm TEXT NOT NULL, exit TEXT NOT NULL, high INTEGER NOT NULL,
    drawdown INTEGER NOT NULL, PRIMARY KEY(arm,exit));
"""


def arm_rows(db, arm):
    return db.execute("SELECT r.* FROM rounds r JOIN legs l ON l.id=r.day WHERE l.arm=?", (arm,)).fetchall()


class MonthLedger(TailLedger):
    def __init__(self, path):
        super().__init__(path)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)

    def scanned(self, slot):
        return self.db.execute("SELECT 1 FROM scans WHERE slot=?", (slot,)).fetchone() is not None

    def select(self, view):
        if self.db.execute("SELECT 1 FROM baskets WHERE day=?", (view["day"],)).fetchone():
            return [], "今天已开过一组模拟挂单"
        existing = {
            r[0]
            for r in self.db.execute(
                """SELECT DISTINCT condition_id FROM rounds WHERE filled>0 OR status IN ('QUEUED','CONFIRMING')"""
            )
        }
        available = []
        for r in view["rows"]:
            if r["eligible"]:
                if r["condition"] in existing:
                    r["reason"] = "此档已有成交或挂单"
                else:
                    available.append(r)
        available.sort(key=lambda r: (-r["edge"], r["ask"] - r["bid"], r["strike"]))
        if available:
            return available[:MAX_LEGS], ""
        return [], view.get("reason") or (
            "达标档位已有成交或挂单"
            if any(r["eligible"] for r in view["rows"])
            else "本次没有可挂单的目标，见各档原因"
        )

    def has_budget(self, month, now):
        for arm in ARMS:
            if any(
                a["available"] * SCALE < STAKE for a in self.accounts_from_rows(arm_rows(self.db, arm), now)
            ):
                return False
            rows = self.db.execute(
                """SELECT r.px,r.target,r.filled,r.status FROM rounds r JOIN legs l ON l.id=r.day
                   JOIN baskets b ON b.day=l.day WHERE l.arm=? AND b.month=?""",
                (arm, month),
            )
            committed = sum(
                cost(r["px"], r["target"] if r["status"] in BOOKING else r["filled"]) for r in rows
            )
            if committed + STAKE > EXPOSURE_CAP:
                return False
        return True

    def record_scan(self, view, books, placed_ms):
        now = placed_ms // 1000
        slot = view["at"] // SCAN_INTERVAL * SCAN_INTERVAL
        with self.db:
            if self.scanned(slot):
                return
            chosen, reason = self.select(view)
            if chosen and (
                now >= slot + SCAN_INTERVAL
                or now - view["spot_at"] > 150
                or month_period(now)["day"] != view["day"]
            ):
                reason = "行情读取跨过本次观察时间，等待新行情"
            if chosen and not reason and not self.has_budget(view["month"], now):
                reason = "本月共同预算已用足或账户可用资金不足"
            orders = []
            if not reason and chosen:
                for r in chosen:
                    b = books.get(r["token"])
                    if (
                        not b
                        or not 0 <= placed_ms - b["received_ms"] <= 8000
                        or not -2000 <= placed_ms - b["source_ms"] <= BOOK_MAX_AGE_MS
                    ):
                        reason = "挂单前缺少新鲜盘口，等待下次扫描"
                        break
                    original = (r.get("bid"), r.get("ask"))
                    check = dict(r)
                    screen_book(check, b)
                    if not check["eligible"] or original != (check.get("bid"), check.get("ask")):
                        reason = "挂单前盘口有变化，等待下次重新比较"
                        break
                if not reason:
                    for arm in ARMS:
                        picks = chosen[:1] if arm == "single" else chosen
                        for i, r in enumerate(picks):
                            budget = STAKE // len(picks) + int(i < STAKE % len(picks))
                            b = books[r["token"]]
                            px, ahead = b["bids"][0]
                            qty = budget * SCALE // px // 10000 * 10000
                            if qty < b["minimum"]:
                                reason = "分档金额低于交易所最小数量，本次两组均跳过"
                            orders.append((arm, r, b, px, ahead, budget, qty))
            if not reason and orders:
                self.db.execute("INSERT INTO baskets VALUES(?,?,?)", (view["day"], view["month"], slot))
                for arm, r, b, px, ahead, budget, qty in orders:
                    key = f"{view['day']}/{arm}/{r['strike']}"
                    self.db.execute(
                        """INSERT INTO rounds(day,event,cut,end_at,status,reason,decision,slug,condition_id,token,
                           strike,placed_ms,expires,px,target,ahead,entry_book) VALUES(?,?,?,?,'QUEUED',?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            key,
                            view["event"],
                            now,
                            view["end"],
                            "等待排队后的公开卖单成交",
                            encode({"spot": view["spot"], "hours": view["hours"], "candidate": r}),
                            r["slug"],
                            r["condition"],
                            r["token"],
                            r["strike"],
                            placed_ms,
                            min(now + ORDER_LIFE, view["end"]),
                            px,
                            qty,
                            ahead,
                            encode(book_evidence(b)),
                        ),
                    )
                    self.db.execute("INSERT INTO legs VALUES(?,?,?,?)", (key, view["day"], arm, budget))
                reason = "两组已按相同总预算挂单，等待成交"
            self.db.execute(
                "INSERT INTO scans VALUES(?,?,?,?,?,?)",
                (slot, now, view["month"], reason, sum(r["eligible"] for r in view["rows"]), encode(view)),
            )

    def mark_drawdowns(self, now):
        with self.db:
            for arm in ARMS:
                for a in self.accounts_from_rows(arm_rows(self.db, arm), now):
                    if a["equity"] is None:
                        continue
                    value = round(a["equity"] * SCALE)
                    self.db.execute(
                        """INSERT INTO peaks VALUES(?,?,max(?,?),max(0,?-?))
                           ON CONFLICT(arm,exit) DO UPDATE SET high=max(peaks.high,?),
                           drawdown=max(peaks.drawdown,peaks.high-?) WHERE ? > peaks.high OR peaks.high-? > peaks.drawdown""",
                        (arm, a["key"], INITIAL, value, INITIAL, value, value, value, value, value),
                    )

    @classmethod
    def snapshot(cls, path, now):
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            runtime = {r["key"]: json.loads(r["value"]) for r in db.execute("SELECT * FROM runtime")}
            latest = db.execute("SELECT view,reason,at FROM scans ORDER BY slot DESC LIMIT 1").fetchone()
            observation = (
                dict(json.loads(latest["view"]), decision=latest["reason"], recorded=latest["at"])
                if latest
                else None
            )
            accounts = []
            for arm in ARMS:
                for a in cls.accounts_from_rows(arm_rows(db, arm), now):
                    peak = db.execute(
                        "SELECT drawdown FROM peaks WHERE arm=? AND exit=?", (arm, a["key"])
                    ).fetchone()
                    a.update(arm=arm, drawdown=(peak[0] if peak else 0) / SCALE)
                    accounts.append(a)
            decisions = [
                dict(r)
                for r in db.execute(
                    "SELECT at,month,reason,qualified FROM scans ORDER BY slot DESC LIMIT 32"
                )
            ]
            positions = [
                dict(r)
                for r in db.execute(
                    """SELECT l.day,l.arm,l.budget,r.event,r.slug,r.strike,r.status,r.reason,r.issue,r.placed_ms,
                   r.px,r.ahead,r.filled,r.recovered_qty,r.proceeds,r.exit_fee,
                   json_extract(r.settlement,'$.payout') AS payout FROM rounds r JOIN legs l ON r.day=l.id
                   ORDER BY r.placed_ms DESC,l.arm,r.strike LIMIT 100"""
                )
            ]
            months = []
            for (month,) in db.execute("SELECT DISTINCT month FROM scans ORDER BY month DESC LIMIT 36"):
                summary = {"month": month}
                for arm in ARMS:
                    rows = db.execute(
                        """SELECT r.* FROM rounds r JOIN legs l ON r.day=l.id
                                      JOIN baskets b ON l.day=b.day WHERE b.month=? AND l.arm=?""",
                        (month, arm),
                    ).fetchall()
                    summary[arm] = {a["key"]: a["realized"] for a in cls.accounts_from_rows(rows, now)}
                months.append(summary)
            coverage = dict(
                db.execute(
                    """SELECT (SELECT count(*) FROM scans) scans,(SELECT count(*) FROM baskets) baskets,
                   (SELECT count(DISTINCT b.day) FROM baskets b JOIN legs l ON l.day=b.day
                    JOIN rounds r ON r.day=l.id WHERE r.filled>0) filled_baskets,
                   (SELECT count(DISTINCT b.month) FROM baskets b JOIN legs l ON l.day=b.day JOIN rounds r ON r.day=l.id
                    WHERE r.filled>0 AND r.settlement IS NOT NULL) months_with_settlements"""
                ).fetchone()
            )
            return dict(
                strategy=STRATEGY,
                mode="PAPER_ONLY",
                as_of=now,
                scale=SCALE,
                budget=STAKE / SCALE,
                cap=EXPOSURE_CAP / SCALE,
                accounts=accounts,
                coverage=coverage,
                observation=observation,
                decisions=decisions,
                positions=positions,
                months=months,
                **runtime,
            )
