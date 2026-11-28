"""Durable, isolated Paper account for publicly observed Tsamam fills."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import defaultdict
from contextlib import closing, contextmanager
from pathlib import Path

from .copy_market import SCALE, STRATEGY, WALLET, fee_for
from .tail_market import cost

INITIAL = 100 * SCALE
RESERVE = 20 * SCALE
DEPLOY = INITIAL - RESERVE
MARKET_CAP = 10 * SCALE
GROUP_CAP = 25 * SCALE
FOLLOW_SECS = 90
MICRO_TTL = 86_400
PORTFOLIO_TTL = 120
LOT = SCALE // 100  # executable limit order quantities, in hundredths of a share

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wallet (id INTEGER PRIMARY KEY CHECK(id=1), cash INTEGER NOT NULL);
INSERT OR IGNORE INTO wallet VALUES(1,100000000);
CREATE TABLE IF NOT EXISTS assets (
 token TEXT PRIMARY KEY, cond TEXT, title TEXT, slug TEXT, outcome TEXT, grp TEXT,
 leader INTEGER DEFAULT 0, leader_at INTEGER DEFAULT 0, shares INTEGER DEFAULT 0,
 basis INTEGER DEFAULT 0, mark INTEGER, mark_at INTEGER, payout INTEGER, book_digest TEXT);
CREATE TABLE IF NOT EXISTS signals (
 key TEXT PRIMARY KEY, token TEXT NOT NULL, tx TEXT NOT NULL, side TEXT NOT NULL,
 at INTEGER NOT NULL, seen_ms INTEGER NOT NULL, size INTEGER NOT NULL, price INTEGER NOT NULL,
 notional INTEGER NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL,
 wanted INTEGER DEFAULT 0, planned INTEGER DEFAULT 0, remaining INTEGER DEFAULT 0,
 filled INTEGER DEFAULT 0, gross INTEGER DEFAULT 0, fees INTEGER DEFAULT 0, fill_ms INTEGER);
CREATE INDEX IF NOT EXISTS signals_pending ON signals(state,token,side);
CREATE INDEX IF NOT EXISTS signals_time ON signals(at);
CREATE TABLE IF NOT EXISTS fills (
 id INTEGER PRIMARY KEY, token TEXT, side TEXT, ms INTEGER, book_ms INTEGER,
 price INTEGER, qty INTEGER, gross INTEGER, fee INTEGER, pnl INTEGER);
CREATE TABLE IF NOT EXISTS depth (
 token TEXT, side TEXT, price INTEGER, used INTEGER NOT NULL,
 PRIMARY KEY(token,side,price));
"""


def distribute(total, weights):
    """Split an integer without bias from processing order or rounding beyond a cap."""
    denom = sum(weights)
    if not denom:
        return [0] * len(weights)
    amounts = [total * w // denom for w in weights]
    order = sorted(range(len(weights)), key=lambda i: -(total * weights[i] % denom))
    for i in order[: total - sum(amounts)]:
        amounts[i] += 1
    return amounts


def cap_groups(rows, field, used, limit):
    groups = defaultdict(list)
    for r in rows:
        groups[r[field]].append(r)
    for key, batch in groups.items():
        weights = [r["allocation"] for r in batch]
        available = max(0, limit - used.get(key, 0))
        if sum(weights) > available:
            for row, amount in zip(batch, distribute(available, weights)):
                row["allocation"] = amount


def buy_cost(qty, price, fee):
    return cost(price, qty) + fee_for(qty, price, fee)


def affordable(budget, price, fee):
    lo, hi = 0, budget * SCALE // price // LOT
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if buy_cost(mid * LOT, price, fee) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return lo * LOT


class CopyLedger:
    def __init__(self, path, *, init=False):
        self.path = Path(path)
        self.db = sqlite3.connect(path, timeout=5, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        if init:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)
            columns = {r[1] for r in self.db.execute("PRAGMA table_info(assets)")}
            if "book_digest" not in columns:
                self.db.execute("ALTER TABLE assets ADD COLUMN book_digest TEXT")

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.rollback()
            raise
        else:
            self.db.commit()

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key, value):
        self.db.execute(
            "INSERT OR REPLACE INTO meta VALUES(?,?)",
            (key, json.dumps(value, ensure_ascii=False)),
        )

    def portfolio(self, view):
        with self.transaction():
            self.put("source", view)
            self.put("portfolio_error", None)
            # Reconcile only after the activity reader has passed the snapshot. A new
            # position snapshot may already include a sale which we have yet to see.
            watermark = self.get("last_poll", 0)
            if self.get("start") and watermark >= view["started"] - 15:
                cutoff = min(watermark, view["started"]) - FOLLOW_SECS
                present = {r["token"] for r in view["positions"]}
                absent = [
                    r[0]
                    for r in self.db.execute(
                        "SELECT token FROM assets WHERE leader>0 AND leader_at<?",
                        (cutoff,),
                    )
                    if r[0] not in present
                ]
                self.db.executemany(
                    "UPDATE assets SET leader=0,leader_at=? WHERE token=?",
                    ((cutoff, token) for token in absent),
                )
                for r in view["positions"]:
                    if r["at"] < cutoff:
                        self.db.execute(
                            """INSERT INTO assets(token,leader,leader_at) VALUES(?,?,?)
                            ON CONFLICT(token) DO UPDATE SET leader=excluded.leader,leader_at=excluded.leader_at
                            WHERE leader_at<=excluded.leader_at""",
                            (r["token"], r["qty"], r["at"]),
                        )

    def observe(self, records, ms):
        with self.transaction():
            source = self.get("source")
            start = self.get("start")
            if start is None:
                if source is None:
                    return
                start = source["at"]
                self.put("start", start)
                self.db.executemany(
                    "INSERT OR IGNORE INTO assets(token,leader,leader_at) VALUES(?,?,?)",
                    ((r["token"], r["qty"], r["at"]) for r in source["positions"]),
                )
            self.expire(ms // 1000)
            for r in records:
                self.record(r, source, start, ms)
            self.allocate()
            self.put("last_poll", ms // 1000)
            self.put("feed_error", None)

    def record(self, r, source, start, ms):
        db = self.db
        if db.execute("SELECT 1 FROM signals WHERE key=?", (r["key"],)).fetchone():
            return
        db.execute(
            """INSERT INTO assets(token,cond,title,slug,outcome,grp) VALUES(:token,:cond,:title,:slug,:outcome,:grp)
            ON CONFLICT(token) DO UPDATE SET cond=excluded.cond,title=excluded.title,slug=excluded.slug,
            outcome=excluded.outcome,grp=excluded.grp""",
            r,
        )
        db.execute(
            """INSERT INTO signals(key,token,tx,side,at,seen_ms,size,price,notional,state,reason)
            VALUES(:key,:token,:tx,:side,:at,:ms,:size,:price,:notional,'HISTORY','启动前成交，仅供参考')""",
            {**r, "ms": ms},
        )
        if r["at"] <= start:
            return
        a = db.execute("SELECT * FROM assets WHERE token=?", (r["token"],)).fetchone()
        buy = r["side"] == "BUY"
        age = ms // 1000 - r["at"]
        # A sell reduces unfilled intentions as well as our already-bought shares.
        leader = a["leader"]
        in_order = r["at"] >= a["leader_at"]
        if in_order:
            after = leader + r["size"] if buy else max(0, leader - r["size"])
            db.execute(
                "UPDATE assets SET leader=?,leader_at=? WHERE token=?",
                (after, r["at"], r["token"]),
            )
        sold = min(leader, r["size"])
        if not buy and in_order and leader:
            for old in db.execute(
                """SELECT key,remaining FROM signals WHERE token=? AND side='BUY'
                    AND state IN ('WAIT','NEW') AND remaining>0""",
                (r["token"],),
            ).fetchall():
                left = old["remaining"] * (leader - sold) // leader
                db.execute(
                    "UPDATE signals SET remaining=?,state=CASE WHEN ?=0 THEN 'DONE' ELSE state END,reason=? WHERE key=?",
                    (left, left, "对方已减仓，按比例撤回待买金额", old["key"]),
                )
        state, reason, wanted = "SKIP", "", 0
        if not in_order or not -2 <= age <= FOLLOW_SECS:
            reason = "成交较早或到达顺序落后，已错过跟单窗口"
        elif a["payout"] is not None:
            reason = "市场已经结算"
        elif buy:
            if (
                source is None
                or ms // 1000 - source["at"] > PORTFOLIO_TTL
                or not source["cash"] + source["marked"]
            ):
                reason = "对方资产估值过期，无法确定比例"
            else:
                wanted = r["notional"] * DEPLOY // (source["cash"] + source["marked"])
                state, reason = (
                    ("NEW", "等待分配")
                    if wanted
                    else ("SKIP", "按比例金额不足百万分之一美元")
                )
        elif not leader:
            reason = "缺少对方卖出前的持仓依据"
        else:
            reserved = db.execute(
                """SELECT COALESCE(SUM(remaining),0) FROM signals
                WHERE token=? AND side='SELL' AND state='WAIT'""",
                (r["token"],),
            ).fetchone()[0]
            wanted = max(0, a["shares"] - reserved) * sold // leader
            state, reason = (
                ("WAIT", "等待可成交买价")
                if wanted
                else ("SKIP", "模拟账本没有可卖份额")
            )
        db.execute(
            "UPDATE signals SET state=?,reason=?,wanted=?,planned=?,remaining=? WHERE key=?",
            (state, reason, wanted, wanted, wanted, r["key"]),
        )

    def allocate(self):
        db = self.db
        rows = [
            dict(r)
            for r in db.execute("""SELECT s.key,s.remaining AS allocation,a.cond,a.grp
              FROM signals s JOIN assets a USING(token) WHERE state='NEW' ORDER BY s.key""")
        ]
        if not rows:
            return
        by_market, by_group = defaultdict(int), defaultdict(int)
        for r in db.execute("""SELECT cond,grp,basis+COALESCE((SELECT SUM(remaining) FROM signals s
            WHERE s.token=a.token AND state='WAIT' AND side='BUY'),0) AS used FROM assets a"""):
            by_market[r["cond"]] += r["used"]
            by_group[r["grp"]] += r["used"]
        cap_groups(rows, "cond", by_market, MARKET_CAP)
        cap_groups(rows, "grp", by_group, GROUP_CAP)
        capital = sum(by_market.values())
        basis = db.execute("SELECT COALESCE(SUM(basis),0) FROM assets").fetchone()[0]
        cash = db.execute("SELECT cash FROM wallet").fetchone()[0]
        capacity = max(0, min(DEPLOY - capital, cash - RESERVE - (capital - basis)))
        weights = [r["allocation"] for r in rows]
        for r, n in zip(rows, distribute(min(capacity, sum(weights)), weights)):
            db.execute(
                "UPDATE signals SET state=?,reason=?,planned=?,remaining=? WHERE key=?",
                (
                    "WAIT" if n else "SKIP",
                    "等可成交卖价" if n else "市场、相关方向或账户额度已满",
                    n,
                    n,
                    r["key"],
                ),
            )

    def expire(self, now):
        # Sub-minimum signals can be combined with a subsequent fresh source fill for up to a day.
        self.db.execute(
            """UPDATE signals SET state='DONE', remaining=0,
              reason=CASE WHEN filled>0 THEN '部分成交，余量到期' ELSE '等待到期 · ' || reason END
              WHERE state='WAIT' AND (at < ? OR (at < ? AND reason NOT LIKE '小额累计%'))""",
            (now - MICRO_TTL, now - FOLLOW_SECS),
        )

    def market_jobs(self, now):
        return [
            dict(r)
            for r in self.db.execute(
                """SELECT a.*,MAX(s.at) AS newest FROM assets a JOIN signals s
            USING(token) WHERE s.state='WAIT' AND s.remaining>0 AND s.at>=? AND payout IS NULL
            GROUP BY a.token ORDER BY newest DESC""",
                (now - FOLLOW_SECS,),
            )
        ]

    def holdings(self):
        return [
            dict(r)
            for r in self.db.execute(
                "SELECT * FROM assets WHERE shares>0 AND payout IS NULL"
            )
        ]

    def explain(self, token, reason):
        self.db.execute(
            """UPDATE signals SET reason=? WHERE token=? AND state='WAIT'
               AND reason NOT LIKE '小额累计%'""",
            (reason, token),
        )

    def book(self, token, book, fee):
        ms = book["received_ms"]
        with self.transaction():
            asset = self.db.execute(
                "SELECT * FROM assets WHERE token=?", (token,)
            ).fetchone()
            if (
                not asset
                or asset["payout"] is not None
                or (asset["mark_at"] or 0) > book["source_ms"]
            ):
                return
            if not -2000 <= ms - book["source_ms"] <= 60_000:
                return
            digest = hashlib.sha256(
                json.dumps([book[k] for k in ("bids", "asks", "minimum", "tick")]).encode()
            ).hexdigest()
            # Mark-only and execution workers share this watermark. Conflicting books
            # with the same exchange timestamp cannot safely restore consumed depth.
            if asset["mark_at"] == book["source_ms"] and digest != asset["book_digest"]:
                return
            self.expire(ms // 1000)
            bid = book["bids"][0][0] if book["bids"] else None
            self.db.execute(
                "UPDATE assets SET mark=?,mark_at=?,book_digest=? WHERE token=?",
                (bid, book["source_ms"], digest, token),
            )
            for side, levels in (("SELL", book["bids"]), ("BUY", book["asks"])):
                displayed = dict(levels)
                for r in self.db.execute(
                    "SELECT price,used FROM depth WHERE token=? AND side=?",
                    (token, side),
                ).fetchall():
                    new = min(r["used"], displayed.get(r["price"], 0))
                    if new != r["used"]:
                        self.db.execute(
                            "UPDATE depth SET used=? WHERE token=? AND side=? AND price=?",
                            (new, token, side, r["price"]),
                        )
                if fee is not None:
                    self.match(token, side, book, fee)

    def match(self, token, side, book, fee):
        db, ms = self.db, book["received_ms"]
        buy = side == "BUY"
        signals = db.execute(
            """SELECT * FROM signals WHERE token=? AND side=? AND state='WAIT'
               AND remaining>0 AND seen_ms<=? ORDER BY at,key""",
            (token, side, ms),
        ).fetchall()
        timely = []
        for r in signals:
            if book["source_ms"] >= max(r["at"] * 1000, r["seen_ms"]):
                timely.append(r)
            elif not r["reason"].startswith("小额累计"):
                self._reasons([r], "等待看到信号后更新的盘口")
        fresh_after = ms // 1000 - FOLLOW_SECS
        if not any(r["at"] >= fresh_after for r in timely):
            return
        levels = book["asks"] if buy else book["bids"]
        if not levels:
            self._reasons(timely, "盘口缺少可成交报价")
            return
        # Only the best displayed level is executable in this simulation. Newly visible
        # depth replenishes capacity; an unchanged quote cannot be consumed twice.
        px, shown = levels[0]
        if px % book["tick"]:
            raise ValueError("盘口价格不符合最小价格单位")
        consumed = db.execute(
            "SELECT used FROM depth WHERE token=? AND side=? AND price=?",
            (token, side, px),
        ).fetchone()
        available = max(0, shown - (consumed[0] if consumed else 0)) // LOT * LOT
        eligible = timely
        while any(r["at"] >= fresh_after for r in eligible):
            weights = [r["remaining"] for r in eligible]
            qty = affordable(sum(weights), px, fee) if buy else sum(weights) // LOT * LOT
            if qty < book["minimum"]:
                self._reasons(eligible, "小额累计 · 未达市场最小份额")
                return
            qty = min(qty, available)
            if qty < book["minimum"]:
                self._reasons(eligible, "可用盘口深度不足")
                return
            gross = cost(px, qty) if buy else px * qty // SCALE
            charge = fee_for(qty, px, fee)
            net = gross + charge if buy else gross - charge
            if net <= 0:
                self._reasons(eligible, "手续费超过本次成交金额")
                return
            used = distribute(net if buy else qty, weights)
            quantities = distribute(qty, used) if buy else used
            fees = distribute(charge, used if buy else quantities)
            notionals = (
                [n - f for n, f in zip(used, fees)]
                if buy
                else distribute(gross, quantities)
            )
            # Enforce each source fill's own limit on exactly the cash and shares
            # that would be booked, including fee and allocation rounding.
            accepted = []
            for r, shares, g, f in zip(eligible, quantities, notionals, fees):
                tolerance = min(5_000, r["price"] // 20)
                ok = (
                    (g + f) * SCALE <= shares * (r["price"] + tolerance)
                    if buy
                    else (g - f) * SCALE >= shares * (r["price"] - tolerance)
                )
                if ok:
                    accepted.append(r)
                elif r["at"] >= fresh_after:
                    intent_size = (
                        affordable(r["remaining"], r["price"], fee) if buy else r["remaining"]
                    )
                    small = intent_size < book["minimum"]
                    reason = "含费买价偏离对方成交价" if buy else "扣费后卖价偏离对方成交价"
                    self._reasons([r], ("小额累计 · " if small else "") + reason)
            if len(accepted) == len(eligible):
                break
            eligible = accepted
        else:
            return
        pnl = self.position_fill(token, side, qty, net)
        db.execute(
            "INSERT INTO fills(token,side,ms,book_ms,price,qty,gross,fee,pnl) VALUES(?,?,?,?,?,?,?,?,?)",
            (token, side, ms, book["source_ms"], px, qty, gross, charge, pnl),
        )
        db.execute(
            """INSERT INTO depth VALUES(?,?,?,?) ON CONFLICT(token,side,price)
                    DO UPDATE SET used=used+excluded.used""",
            (token, side, px, qty),
        )
        total_left = sum(weights) - sum(used)
        remaining_qty = affordable(total_left, px, fee) if buy else total_left
        partial_reason = (
            "小额累计 · 已部分成交"
            if remaining_qty < book["minimum"]
            else "部分成交，等待更多盘口深度"
        )
        for r, n, shares, g, f in zip(eligible, used, quantities, notionals, fees):
            if not n:
                continue
            left = r["remaining"] - n
            # Sub-cent/share rounding residue is retained for aggregation, not spent twice.
            db.execute(
                """UPDATE signals SET remaining=?,filled=filled+?,gross=gross+?,fees=fees+?,fill_ms=?,
                        state=?,reason=? WHERE key=?""",
                (
                    left,
                    shares,
                    g,
                    f,
                    ms,
                    "WAIT" if left else "DONE",
                    partial_reason if left else "已模拟成交",
                    r["key"],
                ),
            )

    def _reasons(self, rows, reason):
        self.db.executemany(
            "UPDATE signals SET reason=? WHERE key=? AND reason!=?",
            ((reason, r["key"], reason) for r in rows),
        )

    def position_fill(self, token, side, qty, net):
        db = self.db
        if side == "BUY":
            changed = db.execute(
                "UPDATE wallet SET cash=cash-? WHERE cash-?>=?", (net, net, RESERVE)
            ).rowcount
            if not changed:
                raise ValueError("模拟资金不足")
            db.execute(
                "UPDATE assets SET shares=shares+?,basis=basis+? WHERE token=?",
                (qty, net, token),
            )
            return 0
        a = db.execute(
            "SELECT basis,shares FROM assets WHERE token=?", (token,)
        ).fetchone()
        if not 0 < qty <= a["shares"]:
            raise ValueError("模拟卖出份额超过持仓")
        basis = a["basis"] * qty // a["shares"]
        db.execute(
            "UPDATE assets SET shares=shares-?,basis=basis-? WHERE token=?",
            (qty, basis, token),
        )
        db.execute("UPDATE wallet SET cash=cash+?", (net,))
        return net - basis

    def settle(self, token, payout, ms):
        with self.transaction():
            db = self.db
            a = db.execute("SELECT * FROM assets WHERE token=?", (token,)).fetchone()
            if not a or a["payout"] is not None:
                return
            if payout not in (0, SCALE // 2, SCALE):
                raise ValueError("兑付价格无效")
            db.execute("UPDATE assets SET payout=? WHERE token=?", (payout, token))
            db.execute(
                "UPDATE signals SET state='DONE',remaining=0,reason='市场已结算，余量撤销' WHERE token=? AND state='WAIT'",
                (token,),
            )
            if a["shares"]:
                gross = payout * a["shares"] // SCALE
                pnl = self.position_fill(token, "SETTLE", a["shares"], gross)
                db.execute(
                    "INSERT INTO fills(token,side,ms,price,qty,gross,fee,pnl) VALUES(?,?,?,?,?,?,0,?)",
                    (token, "SETTLE", ms, payout, a["shares"], gross, pnl),
                )

    @classmethod
    def snapshot(cls, path, now):
        with closing(
            sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=3)
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            meta = {
                r["key"]: json.loads(r["value"])
                for r in db.execute("SELECT * FROM meta")
            }
            cash = db.execute("SELECT cash FROM wallet").fetchone()[0]
            holdings = [
                dict(r)
                for r in db.execute("""SELECT title,outcome,grp,shares,basis,mark,mark_at
                        FROM assets WHERE shares>0 ORDER BY basis DESC""")
            ]
            reserved = db.execute("""SELECT COALESCE(SUM(remaining),0) FROM signals WHERE state='WAIT'
                                  AND side='BUY'""").fetchone()[0]
            basis = sum(r["basis"] for r in holdings)
            marked = sum(r["shares"] * (r["mark"] or 0) // SCALE for r in holdings)
            unpriced = any(r["mark"] is None for r in holdings)
            marks_stale = any(now - (r["mark_at"] or 0) / 1000 > 120 for r in holdings)
            fields = """SELECT s.*,a.title,a.outcome,a.grp FROM signals s JOIN assets a USING(token)"""
            recent = [
                dict(r)
                for r in db.execute(
                    fields
                    + " WHERE state!='HISTORY' ORDER BY seen_ms DESC,at DESC,s.rowid DESC LIMIT 80"
                )
            ]
            history = [
                dict(r)
                for r in db.execute(
                    fields
                    + " WHERE state='HISTORY' ORDER BY at DESC,s.rowid DESC LIMIT 25"
                )
            ]
            fills = [
                dict(r)
                for r in db.execute("""SELECT f.*,a.title,a.outcome FROM fills f JOIN assets a USING(token)
                                                ORDER BY f.id DESC LIMIT 80""")
            ]
            stats = dict(
                db.execute("""SELECT COUNT(*) AS tracked,COALESCE(SUM(filled>0),0) AS matched,
                      COALESCE(SUM(state='WAIT'),0) AS waiting FROM signals WHERE state!='HISTORY'""").fetchone()
            )
            stats["executions"] = db.execute(
                "SELECT COUNT(*) FROM fills WHERE side!='SETTLE'"
            ).fetchone()[0]
            groups = [
                dict(r)
                for r in db.execute("""SELECT grp,SUM(basis) AS cost,SUM(pending) AS pending
                    FROM (SELECT a.grp,basis,COALESCE((SELECT SUM(remaining) FROM signals s
                    WHERE a.token=s.token AND s.state='WAIT' AND s.side='BUY'),0) AS pending FROM assets a)
                    WHERE basis>0 OR pending>0 GROUP BY grp ORDER BY cost+pending DESC""")
            ]
        return {
            **meta,
            "strategy": STRATEGY,
            "mode": "PAPER_ONLY",
            "wallet": WALLET,
            "scale": SCALE,
            "as_of": now,
            "rules": {
                "initial": INITIAL,
                "reserve": RESERVE,
                "deploy": DEPLOY,
                "market_cap": MARKET_CAP,
                "group_cap": GROUP_CAP,
                "follow_seconds": FOLLOW_SECS,
                "fee_inclusive_slippage": True,
            },
            "account": {
                "cash": cash,
                "reserved": reserved,
                "basis": basis,
                "realized": cash + basis - INITIAL,
                "available": max(
                    0, min(DEPLOY - basis - reserved, cash - RESERVE - reserved)
                ),
                "equity": None if unpriced else cash + marked,
                "mark_stale": marks_stale,
            },
            "counts": stats,
            "holdings": holdings,
            "groups": groups,
            "recent": recent,
            "history": history,
            "fills": fills,
        }
