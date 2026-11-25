"""Durable paired Paper accounting. Both exit rules consume one shared entry receipt."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from decimal import ROUND_CEILING, Decimal

from .tail_market import (
    BOOK_MAX_AGE_MS,
    DECISION_WINDOW,
    EXPOSURE_CAP,
    INDEX_GRACE,
    INITIAL,
    ORDER_LIFE,
    SCALE,
    STAKE,
    cost,
    units,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds(
 day TEXT PRIMARY KEY, event TEXT NOT NULL, cut INTEGER NOT NULL, end_at INTEGER NOT NULL,
 status TEXT NOT NULL, reason TEXT NOT NULL, decision TEXT NOT NULL,
 slug TEXT, condition_id TEXT, token TEXT, strike INTEGER,
 placed_ms INTEGER, expires INTEGER, px INTEGER NOT NULL DEFAULT 0, target INTEGER NOT NULL DEFAULT 0,
 ahead INTEGER NOT NULL DEFAULT 0, filled INTEGER NOT NULL DEFAULT 0,
 entry_book TEXT, recovered_qty INTEGER NOT NULL DEFAULT 0, proceeds INTEGER NOT NULL DEFAULT 0,
 exit_fee INTEGER NOT NULL DEFAULT 0, exit_watch TEXT, exit_receipt TEXT, settlement TEXT,
 marked_bid INTEGER, mark_at INTEGER, issue TEXT, last_poll INTEGER
);
CREATE TABLE IF NOT EXISTS prints(
 id TEXT PRIMARY KEY, day TEXT NOT NULL, ts INTEGER NOT NULL, price INTEGER NOT NULL, qty INTEGER NOT NULL,
 queue_used INTEGER NOT NULL, fill INTEGER NOT NULL, tx TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS prints_by_day ON prints(day, ts);
CREATE TABLE IF NOT EXISTS runtime(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
BOOKING = ("QUEUED", "CONFIRMING")
STRATEGY = "TAIL_R1_DAILY_PAPER_V1"


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def book_evidence(book):
    return {key: book[key] for key in ("source_ms", "received_ms", "hash", "minimum", "tick")} | {
        "bids": book["bids"][:5],
        "asks": book["asks"][:2],
    }


def recover_sale(book, total, basis, fee, *, original_quantity=None, original_cost=None):
    """Only return a sale if visible depth at net 2x can recover the entire purchase cost."""
    if not total or not basis:
        return None
    rate, exponent = fee
    remaining, gross, charged, sold, legs = basis, 0, 0, 0, []
    for px, visible in book["bids"]:
        p = Decimal(px) / SCALE
        fee_per_share = rate * (p * (1 - p)) ** exponent
        net_px = Decimal(px) - SCALE * fee_per_share
        if net_px <= 0 or net_px * (original_quantity or total) < 2 * (original_cost or basis) * SCALE:
            break
        rounded_cost = remaining + (10 if fee_per_share else 0)
        needed = int((Decimal(rounded_cost) * SCALE / net_px).to_integral_value(rounding=ROUND_CEILING))
        # Quantities in 0.01-share lots. Respect the exchange minimum on the whole order.
        min_qty = max(0, book["minimum"] - sold)
        wanted = ((max(min_qty, needed) + 9999) // 10000) * 10000
        qty = min(visible, total - sold, wanted) // 10000 * 10000
        if not qty:
            continue
        leg_gross = px * qty // SCALE
        # Round upward to five decimal places per level for a conservative Paper exit.
        leg_fee = 10 * int((qty * fee_per_share / 10).to_integral_value(rounding=ROUND_CEILING))
        gross += leg_gross
        charged += leg_fee
        sold += qty
        legs.append([px, qty, leg_fee])
        remaining = basis - (gross - charged)
        if remaining <= 0 and sold >= book["minimum"]:
            return {
                "qty": sold,
                "gross": gross,
                "fee": charged,
                "net": gross - charged,
                "legs": legs,
                "fee_rate": str(rate),
                "fee_exponent": exponent,
                "book": book_evidence(book),
            }
    return None


class TailLedger:
    def __init__(self, path):
        self.path = path
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def remember(self, key, value):
        with self.db:
            self.db.execute(
                "INSERT INTO runtime VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, encode(value)),
            )

    def seen(self, day):
        return self.db.execute("SELECT 1 FROM rounds WHERE day=?", (day,)).fetchone() is not None

    def decide(self, snapshot, book, placed_ms):
        if (
            not snapshot["formal"]
            or not snapshot["cut"] * 1000 <= placed_ms < (snapshot["cut"] + DECISION_WINDOW) * 1000
        ):
            return
        chosen, reason = snapshot["chosen"], snapshot["reason"]
        with self.db:
            if self.seen(snapshot["day"]):
                return
            if not reason:
                px = round(chosen["bid"] * SCALE)
                if (
                    not 30000 <= px <= 70000
                    or not book["bids"]
                    or not book["asks"]
                    or book["bids"][0][0] != px
                    or book["asks"][0][0] != round(chosen["ask"] * SCALE)
                    or px % book["tick"]
                    or not 0 <= placed_ms - book["received_ms"] <= 4000
                    or not -2000 <= placed_ms - book["source_ms"] <= BOOK_MAX_AGE_MS
                ):
                    raise ValueError("入场复核盘口已变化，等待整组重新读取")
                target = (STAKE * SCALE // px) // 10000 * 10000
                if target < book["minimum"]:
                    reason = "预算不足以满足官方最小份额"
                accounts = self._accounts(self.db, placed_ms // 1000)
                if any(
                    a["available"] < STAKE / SCALE or a["exposure"] + STAKE / SCALE > EXPOSURE_CAP / SCALE
                    for a in accounts
                ):
                    reason = "模拟账户可用资金或同方向额度不足"
            status = "SKIPPED" if reason else "QUEUED"
            self.db.execute(
                """INSERT INTO rounds(day,event,cut,end_at,status,reason,decision,slug,condition_id,
                token,strike,placed_ms,expires,px,target,ahead,entry_book) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    snapshot["day"],
                    snapshot["event"],
                    snapshot["cut"],
                    snapshot["end"],
                    status,
                    reason,
                    encode(snapshot),
                    chosen and chosen["slug"],
                    chosen and chosen["condition"],
                    chosen and chosen["token"],
                    chosen and chosen["strike"],
                    None if reason else placed_ms,
                    None if reason else placed_ms // 1000 + ORDER_LIFE,
                    0 if reason else px,
                    0 if reason else target,
                    0 if reason else book["bids"][0][1],
                    None if reason else encode(book_evidence(book)),
                ),
            )

    def missed(self, p):
        reason = "观察窗口结束，未取得可核验的完整行情"
        with self.db:
            self.db.execute(
                """INSERT OR IGNORE INTO rounds(day,event,cut,end_at,status,reason,decision)
                               VALUES(?,?,?,?,'MISSED',?,?)""",
                (p["day"], p["event"], p["cut"], p["end"], reason, encode(p)),
            )

    def active(self, now):
        return [
            dict(r)
            for r in self.db.execute(
                """SELECT * FROM rounds WHERE status IN ('QUEUED','CONFIRMING')
                    OR (settlement IS NULL AND (filled>0 OR (slug IS NOT NULL AND end_at<=?)))
                    ORDER BY end_at""",
                (now,),
            )
        ]

    def observe_prints(self, day, prints, now, *, paper_book=""):
        with self.db:
            row = self.db.execute("SELECT * FROM rounds WHERE day=?", (day,)).fetchone()
            if row["status"] not in BOOKING:
                return
            filled, ahead = row["filled"], row["ahead"]
            for trade in sorted(prints, key=lambda r: int(r["timestamp"])):
                ts = int(trade["timestamp"])
                if not row["placed_ms"] < ts * 1000 < row["expires"] * 1000 or ts > now:
                    continue
                if (
                    trade["side"] != "SELL"
                    or str(trade["token_id"]) != row["token"]
                    or trade["condition_id"].lower() != row["condition_id"]
                    or abs(Decimal(str(trade["price"])) * SCALE - row["px"]) > 1
                ):
                    continue
                tx, qty = trade.get("transaction_hash"), units(trade["size"])
                if not isinstance(tx, str) or not tx.strip() or not qty or filled >= row["target"]:
                    continue
                identity = encode([tx, trade.get("proxy_wallet"), row["token"], ts, row["px"], qty])
                key = hashlib.sha256((paper_book + identity).encode()).hexdigest()
                used = min(ahead, qty)
                fill = min(row["target"] - filled, qty - used)
                inserted = self.db.execute(
                    "INSERT OR IGNORE INTO prints VALUES(?,?,?,?,?,?,?,?)",
                    (key, day, ts, row["px"], qty, used, fill, tx),
                ).rowcount
                if inserted:
                    ahead -= used
                    filled += fill
            if filled == row["target"]:
                status, reason = "FILLED", "已按排队后的公开成交量记账"
            elif now >= row["expires"] + INDEX_GRACE:
                status, reason = "EXPIRED", "挂单到期，保留已成交份额"
            elif now >= row["expires"]:
                status, reason = "CONFIRMING", "挂单已到期，等待公开成交索引补齐"
            else:
                status, reason = "QUEUED", "等待同价主动卖单消耗前方队列"
            self.db.execute(
                "UPDATE rounds SET filled=?,ahead=?,status=?,reason=?,issue=NULL,last_poll=? WHERE day=?",
                (filled, ahead, status, reason, now, day),
            )

    def issue(self, day, message):
        with self.db:
            self.db.execute("UPDATE rounds SET issue=?,exit_watch=NULL WHERE day=?", (message, day))

    def position_book(self, row, book, fee):
        day = row["day"]
        bid = book["bids"][0][0] if book["bids"] else 0
        with self.db:
            self.db.execute(
                "UPDATE rounds SET marked_bid=?,mark_at=?,issue=NULL WHERE day=?",
                (bid, book["received_ms"] // 1000, day),
            )
            if (
                row["recovered_qty"]
                or row["status"] in BOOKING
                or row["end_at"] * 1000 <= book["received_ms"]
            ):
                return
            sale = recover_sale(book, row["filled"], cost(row["px"], row["filled"]), fee)
            watch = json.loads(row["exit_watch"]) if row["exit_watch"] else None
            if not sale:
                self.db.execute("UPDATE rounds SET exit_watch=NULL WHERE day=?", (day,))
                return
            if not watch or book["received_ms"] - watch["received_ms"] > 90_000:
                self.db.execute(
                    "UPDATE rounds SET exit_watch=? WHERE day=?", (encode(book_evidence(book)), day)
                )
                return
            if book["received_ms"] - watch["received_ms"] < 1000 or book["source_ms"] <= watch["source_ms"]:
                return
            sale.update(first_book=watch, at=book["received_ms"] // 1000)
            self.db.execute(
                """UPDATE rounds SET recovered_qty=?,proceeds=?,exit_fee=?,exit_receipt=?,
                            exit_watch=NULL WHERE day=? AND recovered_qty=0 AND settlement IS NULL""",
                (sale["qty"], sale["net"], sale["fee"], encode(sale), day),
            )

    def settle(self, row, result, now, *, early_resolution=False):
        if (now < row["end_at"] and not early_resolution) or row["status"] in BOOKING:
            return
        with self.db:
            self.db.execute(
                "UPDATE rounds SET settlement=?,issue=NULL,exit_watch=NULL WHERE day=? AND settlement IS NULL",
                (encode(dict(result, at=now)), row["day"]),
            )

    @staticmethod
    def _accounts(db, now):
        rows = db.execute(
            "SELECT px,target,filled,status,recovered_qty,proceeds,exit_fee,settlement,marked_bid,mark_at FROM rounds"
        ).fetchall()
        return TailLedger.accounts_from_rows(rows, now)

    @staticmethod
    def accounts_from_rows(rows, now):
        accounts = []
        for key, label in (("hold", "持有到官方结算"), ("recover", "翻倍先收回本金")):
            cash, realized, reserve, open_cost, marks, fees = INITIAL, 0, 0, 0, 0, 0
            reliable = True
            opened = closed = 0
            for r in rows:
                basis = cost(r["px"], r["filled"])
                if r["status"] in BOOKING:
                    reserve += cost(r["px"], r["target"]) - basis
                if not r["filled"]:
                    continue
                opened += 1
                qty_sold = r["recovered_qty"] if key == "recover" else 0
                net = r["proceeds"] if qty_sold else 0
                fees += r["exit_fee"] if qty_sold else 0
                held = r["filled"] - qty_sold
                sold_basis = basis * qty_sold // r["filled"]
                cash += net - basis
                realized += net - sold_basis
                if r["settlement"]:
                    payout = held * json.loads(r["settlement"])["payout"] // SCALE
                    cash += payout
                    realized += payout - (basis - sold_basis)
                    closed += 1
                elif held:
                    open_cost += basis - sold_basis
                    reliable &= r["mark_at"] is not None and 0 <= now - r["mark_at"] <= 120
                    marks += held * (r["marked_bid"] or 0) // SCALE
            accounts.append(
                {
                    "key": key,
                    "label": label,
                    "initial": INITIAL / SCALE,
                    "available": (cash - reserve) / SCALE,
                    "reserve": reserve / SCALE,
                    "open_cost": open_cost / SCALE,
                    "exposure": (open_cost + reserve) / SCALE,
                    "realized": realized / SCALE,
                    "equity": (cash + marks) / SCALE if reliable else None,
                    "fees": fees / SCALE,
                    "entries": opened,
                    "settled": closed,
                }
            )
        return accounts

    @classmethod
    def snapshot(cls, path, now):
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            state = {r["key"]: json.loads(r["value"]) for r in db.execute("SELECT * FROM runtime")}
            rows = [dict(r) for r in db.execute("SELECT * FROM rounds ORDER BY day DESC LIMIT 90")]
            for r in rows:
                for key in ("decision", "entry_book", "exit_receipt", "settlement", "exit_watch"):
                    r[key] = json.loads(r[key]) if r[key] else None
            prints = [dict(r) for r in db.execute("SELECT * FROM prints ORDER BY ts DESC,id DESC LIMIT 50")]
            coverage = dict(
                db.execute(
                    """SELECT count(*) AS observed, count(placed_ms) AS ordered,
                    count(CASE WHEN filled>0 THEN 1 END) AS filled,
                    count(CASE WHEN placed_ms IS NOT NULL AND filled=0 AND settlement IS NOT NULL THEN 1 END) AS unfilled_resolved,
                    count(CASE WHEN placed_ms IS NOT NULL AND filled=0 AND json_extract(settlement,'$.payout')=? THEN 1 END) AS unfilled_wins
                    FROM rounds""",
                    (SCALE,),
                ).fetchone()
            )
            return {
                "strategy": STRATEGY,
                "mode": "PAPER_ONLY",
                "as_of": now,
                "scale": SCALE,
                "stake": STAKE / SCALE,
                "cap": EXPOSURE_CAP / SCALE,
                "coverage": coverage,
                "accounts": cls._accounts(db, now),
                "rounds": rows,
                "prints": prints,
                **state,
            }
