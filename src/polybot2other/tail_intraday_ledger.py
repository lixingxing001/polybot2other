"""Isolated ledger for decisions on the five-minute grid of a daily market."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

from . import tail_intraday_direct
from .tail_intraday_market import ENTRY_GRACE, INTERVAL, SELECTION, upcoming
from .tail_ledger import BOOKING, TailLedger, encode
from .tail_market import NY, SCALE, STAKE, period

STRATEGY = "TAIL_R1_DAILY_5M_PAPER_V1"
SCHEMA = """
CREATE TABLE IF NOT EXISTS closes(at INTEGER PRIMARY KEY, price REAL NOT NULL CHECK(price>0));
CREATE UNIQUE INDEX IF NOT EXISTS one_scan_per_slot ON rounds(cut);
CREATE UNIQUE INDEX IF NOT EXISTS one_exposure_per_expiry ON rounds(end_at)
    WHERE status IN ('QUEUED','CONFIRMING') OR filled>0;
CREATE INDEX IF NOT EXISTS rounds_by_expiry ON rounds(end_at,cut);
CREATE INDEX IF NOT EXISTS placed_rounds ON rounds(end_at) WHERE placed_ms IS NOT NULL;
"""


def outcomes(rows, now):
    accounts = TailLedger.accounts_from_rows(rows, now)
    final = all(
        r["status"] not in BOOKING and (not r["filled"] or r["settlement"])
        for r in rows
    )
    return {
        "ordered": len(rows),
        "filled": sum(r["filled"] > 0 for r in rows),
        "final": final,
        "hold": accounts[0]["realized"],
        "recover": accounts[1]["realized"],
    }


def baseline_periods(snapshot, now):
    if (
        snapshot.get("strategy") != "TAIL_R1_DAILY_PAPER_V1"
        or snapshot.get("mode") != "PAPER_ONLY"
        or not 0 <= now - snapshot["heartbeat"] <= 180
    ):
        raise ValueError("原版日度模拟盘暂不可核验")
    result = {}
    for row in snapshot["rounds"]:
        r = dict(row)
        if r["settlement"]:
            r["settlement"] = encode(r["settlement"])
        result[r["event"]] = {
            **outcomes([r] if r["placed_ms"] is not None else [], now),
            "judged": r["status"] != "MISSED",
            "status": r["status"],
        }
    return result


class IntradayLedger(TailLedger):
    def __init__(self, path):
        super().__init__(path)
        self.db.executescript(SCHEMA + tail_intraday_direct.SCHEMA)

    def start_at(self, now):
        slot = now // INTERVAL * INTERVAL
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO runtime VALUES ('first_slot',?)",
                (encode(slot if now - slot < ENTRY_GRACE else slot + INTERVAL),),
            )
        return json.loads(
            self.db.execute(
                "SELECT value FROM runtime WHERE key='first_slot'"
            ).fetchone()[0]
        )

    def active(self, now):
        return [
            dict(r)
            for r in self.db.execute(
                """SELECT * FROM rounds WHERE placed_ms IS NOT NULL AND settlement IS NULL
               AND (status IN ('QUEUED','CONFIRMING') OR filled>0 OR end_at<=?) ORDER BY end_at,cut""",
                (now,),
            )
        ]

    @staticmethod
    def _accounts(db, now):
        rows = db.execute("SELECT * FROM rounds WHERE placed_ms IS NOT NULL").fetchall()
        return TailLedger.accounts_from_rows(rows, now)

    def record_downtime(self, first_slot, current_slot, now):
        last = self.db.execute("SELECT max(cut) FROM rounds").fetchone()[0]
        start = first_slot if last is None else last + INTERVAL
        if start >= current_slot:
            return
        with self.db:
            for cut in range(start, current_slot, INTERVAL):
                p = upcoming(cut)
                self.db.execute(
                    """INSERT OR IGNORE INTO rounds(day,event,cut,end_at,status,reason,decision)
                    VALUES(?,?,?,?,'MISSED','该轮没有采集记录',?)""",
                    (str(cut), p["event"], cut, p["end"], encode({**p, "at": now})),
                )

    def miss_slot(self, p, now, message):
        with self.db:
            self.db.execute(
                """INSERT OR IGNORE INTO rounds(day,event,cut,end_at,status,reason,decision)
                            VALUES(?,?,?,?,'MISSED',?,?)""",
                (
                    str(p["cut"]),
                    p["event"],
                    p["cut"],
                    p["end"],
                    message,
                    encode({**p, "at": now}),
                ),
            )

    def record_slot(self, view, book, placed_ms):
        slot, end = view["cut"], view["end"]
        if not slot * 1000 <= placed_ms < min(slot + ENTRY_GRACE, end) * 1000:
            self.miss_slot(view, placed_ms // 1000, "已过本轮行情有效时间，等待下一轮")
            return False
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.seen(str(slot)):
                return True
            prior = self.db.execute(
                """SELECT status,filled FROM rounds WHERE end_at=?
                                 AND (filled>0 OR status IN ('QUEUED','CONFIRMING')) LIMIT 1""",
                (end,),
            ).fetchone()
            if prior:
                reason = (
                    "本期已有买入，继续管理持仓"
                    if prior["filled"]
                    else "上一笔挂单还在排队或核对成交"
                )
                view = {**view, "reason": reason}
            self._write_decision(view, book, placed_ms, str(slot))
            if view.get("selection_policy") == SELECTION:
                self.db.execute("INSERT OR IGNORE INTO runtime VALUES ('all_strikes_since',?)", (encode(slot),))
            action = self.db.execute(
                "SELECT status,reason FROM rounds WHERE cut=?", (slot,)
            ).fetchone()
            self.db.execute(
                "INSERT OR REPLACE INTO runtime VALUES ('observation',?)",
                (
                    encode(
                        {**view, "status": action["status"], "reason": action["reason"]}
                    ),
                ),
            )

        return True

    @classmethod
    def decision_detail(cls, path, cut):
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("""
                SELECT cut,end_at,status,reason,placed_ms,filled,decision,
                       (SELECT max(cut) FROM rounds WHERE cut<r.cut) AS previous_cut,
                       (SELECT min(cut) FROM rounds WHERE cut>r.cut) AS next_cut
                FROM rounds r WHERE cut=?""", (cut,)).fetchone()
        if row is None:
            return None
        data = dict(row)
        observation = json.loads(data.pop("decision"))
        return {**data, "strategy": STRATEGY, "mode": "PAPER_ONLY", "samples": observation.get("samples"),
                "spot": observation.get("spot"), "chosen": observation.get("chosen"),
                "selection_policy": observation.get("selection_policy"),
                "strikes": observation.get("strikes") if observation.get("selection_policy") == SELECTION else None}

    @classmethod
    def snapshot(cls, path, now):
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            run = {
                r["key"]: json.loads(r["value"])
                for r in db.execute("SELECT * FROM runtime")
            }
            base = run.pop("baseline", {})
            recent = [
                dict(r)
                for r in db.execute("""SELECT cut,end_at,status,reason,strike,placed_ms,
                   json_extract(decision,'$.at') AS at,json_extract(decision,'$.chosen.mid') AS mid,
                   json_extract(decision,'$.chosen.hits') AS hits,json_extract(decision,'$.samples') AS samples
                   FROM rounds ORDER BY cut DESC LIMIT 96""")
            ]
            orders = [
                dict(r)
                for r in db.execute("""SELECT cut,end_at,strike,event,slug,status,reason,issue,placed_ms,
                    px,target,filled,recovered_qty,proceeds,exit_fee,json_extract(settlement,'$.payout') AS payout
                    FROM rounds WHERE placed_ms IS NOT NULL ORDER BY cut DESC LIMIT 50""")
            ]
            totals = dict(
                db.execute("""SELECT count(CASE WHEN status!='MISSED' THEN 1 END) checks,
                                count(CASE WHEN status='MISSED' THEN 1 END) missed,count(placed_ms) orders,
                                count(CASE WHEN filled>0 THEN 1 END) fills FROM rounds""").fetchone()
            )
            periods = []
            for (
                end,
                event,
                checks,
                missed,
            ) in db.execute("""SELECT end_at,event,sum(status!='MISSED'),sum(status='MISSED')
                 FROM rounds GROUP BY end_at,event ORDER BY end_at DESC LIMIT 30"""):
                rows = db.execute(
                    "SELECT * FROM rounds WHERE end_at=? AND placed_ms IS NOT NULL",
                    (end,),
                ).fetchall()
                d = datetime.fromtimestamp(end, NY).date()
                start = period(d - timedelta(days=1))["end"]
                fast = outcomes(rows, now)
                old = base.get(event)
                if now < end:
                    comparison = "本期进行中"
                elif run.get("first_slot", now) > start:
                    comparison = "本期中途开始"
                elif checks != (end - start) // INTERVAL or missed:
                    comparison = "有未完成的判断"
                elif not old or not old["judged"]:
                    comparison = "缺原版正式判断"
                elif not fast["final"] or not old["final"]:
                    comparison = "等待结算或成交核对"
                else:
                    comparison = "可对照"
                periods.append(
                    {
                        "day": d.isoformat(),
                        "checks": checks,
                        "missed": missed,
                        "fast": fast,
                        "baseline": old,
                        "comparison": comparison,
                    }
                )
            return {
                **run,
                "next_scan": max(
                    run.get("first_slot", 0), (now // INTERVAL + 1) * INTERVAL
                ),
                "strategy": STRATEGY,
                "mode": "PAPER_ONLY",
                "as_of": now,
                "scale": SCALE,
                "stake": STAKE / SCALE,
                "interval": INTERVAL,
                "accounts": cls._accounts(db, now),
                "direct": tail_intraday_direct.snapshot(db),
                "coverage": totals,
                "decisions": recent,
                "orders": orders,
                "periods": periods,
            }
