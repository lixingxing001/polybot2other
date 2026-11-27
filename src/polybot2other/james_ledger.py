"""Two isolated forward-only Paper accounts following JamesBonder007's public buys."""

from __future__ import annotations

import json
import sqlite3
import time
from decimal import Decimal

from .copy_ledger import LOT, affordable
from .copy_market import fee_for
from .tail_market import SCALE, cost, units

INITIAL = 100 * SCALE
STAKE = 10 * SCALE
EVENT_CAP = 20 * SCALE
TOTAL_CAP = 80 * SCALE
TOLERANCE = 5_000
SIGNAL_MS = 30_000
BOOK_MS = 3_000
ARMS = ("hold", "exit")
BANDS = ("80_97", "97_100")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS accounts(arm TEXT PRIMARY KEY,cash INTEGER NOT NULL CHECK(cash>=0));
INSERT OR IGNORE INTO accounts VALUES('hold',100000000),('exit',100000000);
CREATE TABLE IF NOT EXISTS markets(
 slug TEXT PRIMARY KEY,cond TEXT UNIQUE,event TEXT,title TEXT,end INTEGER,
 payload TEXT NOT NULL,official TEXT);
CREATE TABLE IF NOT EXISTS signals(
 key TEXT PRIMARY KEY,slug TEXT NOT NULL,cond TEXT NOT NULL,token TEXT NOT NULL,side TEXT NOT NULL,
 trade_ms INTEGER NOT NULL,seen_ms INTEGER NOT NULL,price INTEGER NOT NULL,qty INTEGER NOT NULL,
 band TEXT,state TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS signal_jobs ON signals(state,slug);
CREATE TABLE IF NOT EXISTS signal_labels(key TEXT PRIMARY KEY,title TEXT,event TEXT,outcome TEXT);
CREATE TABLE IF NOT EXISTS sale_clock(slug TEXT,token TEXT,at_ms INTEGER NOT NULL,
 PRIMARY KEY(slug,token));
CREATE TABLE IF NOT EXISTS positions(
 arm TEXT,slug TEXT,token TEXT,outcome TEXT,opened_ms INTEGER,entry_key TEXT,band TEXT,
 start_qty INTEGER NOT NULL,start_basis INTEGER NOT NULL,qty INTEGER NOT NULL CHECK(qty>=0),
 basis INTEGER NOT NULL CHECK(basis>=0),net_receipts INTEGER NOT NULL,fees INTEGER NOT NULL,
 exit_key TEXT,closed_ms INTEGER,closed_by TEXT,PRIMARY KEY(arm,slug));
CREATE INDEX IF NOT EXISTS open_positions ON positions(slug) WHERE closed_ms IS NULL;
CREATE TABLE IF NOT EXISTS marks(slug TEXT,token TEXT,source_ms INTEGER,bid INTEGER,
 PRIMARY KEY(slug,token));
CREATE TABLE IF NOT EXISTS consumed(slug TEXT,price INTEGER,qty INTEGER,PRIMARY KEY(slug,price));
CREATE TABLE IF NOT EXISTS log(id INTEGER PRIMARY KEY,arm TEXT,slug TEXT,token TEXT,side TEXT,
 at_ms INTEGER,action TEXT,price INTEGER,qty INTEGER,amount INTEGER,fee INTEGER,reason TEXT,key TEXT);
CREATE INDEX IF NOT EXISTS log_latest ON log(at_ms DESC,id DESC);
"""


def _band(px):
    if not 800_000 <= px < SCALE:
        return None
    return "80_97" if px < 970_000 else "97_100"


def _book(row, now):
    if not row or not now - BOOK_MS <= row["source_ms"] <= row["received_ms"] <= now:
        return None
    bids = sorted(((units(p), units(q)) for p, q in row["bids"]), reverse=True)
    asks = sorted((units(p), units(q)) for p, q in row["asks"])
    if any(not 0 < p < SCALE or not q for p, q in bids + asks):
        return None
    if bids and asks and bids[0][0] >= asks[0][0]:
        return None
    minimum, tick = units(row["min_size"]), units(row["tick"])
    rate = Decimal(str(row["fee_rate"]))
    exponent = Decimal(str(row.get("fee_exponent", 1)))
    if not (
        0 < tick <= SCALE
        and minimum > 0
        and rate.is_finite()
        and 0 <= rate <= 1
        and exponent.is_finite()
        and exponent == int(exponent)
        and 0 <= exponent <= 4
    ):
        return None
    return {
        "bids": bids,
        "asks": asks,
        "source": row["source_ms"],
        "requested": row.get("requested_ms", row["received_ms"]),
        "received": row["received_ms"],
        "minimum": minimum,
        "fee": (rate, int(exponent)),
    }


def _buy(book, signal, budget):
    """Walk only executable levels; both wallets receive exactly this simulated fill."""
    total = gross = fees = 0
    limit = min(SCALE - 1, signal["price"] + TOLERANCE)
    remaining = signal["qty"]
    for px, shown in book["asks"]:
        if px > limit:
            break
        qty = min(affordable(budget, px, book["fee"]), shown, remaining) // LOT * LOT
        if qty == 0:
            continue
        amount, fee = cost(px, qty), fee_for(qty, px, book["fee"])
        if (amount + fee) * SCALE > limit * qty:
            break
        total += qty
        gross += amount
        fees += fee
        remaining -= qty
        budget -= amount + fee
    return total, gross, fees


class JamesLedger:
    def __init__(self, path, *, start_ms=None):
        self.boot = int(time.time() * 1000) if start_ms is None else start_ms
        self.db = sqlite3.connect(path, timeout=5, isolation_level="IMMEDIATE")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO meta VALUES('started',?)", (str(self.boot),)
            )

    def close(self):
        self.db.close()

    def set_health(self, value):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO meta VALUES('health',?)", (json.dumps(value),)
            )

    def _log(
        self,
        arm,
        slug,
        now,
        action,
        reason,
        *,
        token=None,
        side=None,
        px=None,
        qty=0,
        amount=0,
        fee=0,
        key=None,
    ):
        self.db.execute(
            "INSERT INTO log VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?)",
            (arm, slug, token, side, now, action, px, qty, amount, fee, reason, key),
        )

    def _skip(self, s, now, reason):
        self.db.execute("UPDATE signals SET state='SKIP' WHERE key=?", (s["key"],))
        self._log(
            "both" if s["side"] == "BUY" else "exit",
            s["slug"],
            now,
            "SKIP",
            reason,
            token=s["token"],
            px=s["price"],
            key=s["key"],
        )

    def _expire(self, now):
        for s in self.db.execute(
            """SELECT * FROM signals WHERE state='PENDING'
                AND (trade_ms<? OR seen_ms<?)""",
            (now - SIGNAL_MS, self.boot),
        ).fetchall():
            self._skip(
                s,
                now,
                "超过30秒或采集器已重启，剩余持仓等待官方结算"
                if s["side"] == "SELL"
                else "超过30秒或采集器已重启，跳过本次买入",
            )

    def observe(self, trades, now_ms):
        def at(row):
            return (
                int(row["at_ms"])
                if row.get("at_ms") is not None
                else int(row["at"]) * 1000
            )

        # Process a sell after buys of the same timestamp. Their relative order is unknown.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._expire(now_ms)
            for trade in sorted(
                trades, key=lambda r: (at(r), r["side"] == "SELL", r["key"])
            ):
                trade_ms, seen_ms = at(trade), int(trade.get("observed_ms", now_ms))
                if not self.boot < trade_ms <= seen_ms <= now_ms:
                    continue
                slug, cond, token, key = (
                    trade["slug"],
                    trade["condition"],
                    trade["token"],
                    trade["key"],
                )
                px, qty = units(trade["price"]), units(trade["size"])
                side = trade["side"]
                if (
                    not all((slug, cond, token, key))
                    or side not in ("BUY", "SELL")
                    or not 0 < px <= SCALE
                    or not qty
                ):
                    continue
                added = self.db.execute(
                    "INSERT OR IGNORE INTO signals VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        key,
                        slug,
                        cond,
                        token,
                        side,
                        trade_ms,
                        seen_ms,
                        px,
                        qty,
                        _band(px),
                        "PENDING",
                    ),
                ).rowcount
                if not added:
                    continue
                # Public trade labels remain available for skipped signals that never need a book.
                self.db.execute(
                    "INSERT INTO signal_labels VALUES(?,?,?,?)",
                    (
                        key,
                        trade.get("title"),
                        trade.get("event_slug"),
                        trade.get("outcome"),
                    ),
                )
                s = self.db.execute(
                    "SELECT * FROM signals WHERE key=?", (key,)
                ).fetchone()
                if side == "SELL":
                    self._observe_sale(s, now_ms)
                    continue
                if s["band"] is None:
                    self._skip(s, seen_ms, "钱包买入价在80至不足100美分的样本区间外")
                    continue
                self._log(
                    "both",
                    slug,
                    seen_ms,
                    "SIGNAL",
                    "已观察到钱包买入，等待成交后取得的新盘口",
                    token=token,
                    px=px,
                    qty=qty,
                    key=key,
                )
                if trade_ms < now_ms - SIGNAL_MS:
                    self._skip(s, now_ms, "买入公开时已超过30秒")
                elif self.db.execute(
                    "SELECT 1 FROM positions WHERE slug=? LIMIT 1", (slug,)
                ).fetchone():
                    self._skip(s, now_ms, "本市场已完成一次配对入场")
                elif self.db.execute(
                    "SELECT 1 FROM sale_clock WHERE slug=? AND token=? AND at_ms>=?",
                    (slug, token, trade_ms),
                ).fetchone():
                    self._skip(s, now_ms, "入场前已观察到该份额同秒或稍后的卖出")

    def _observe_sale(self, s, now):
        slug, token, key, at = s["slug"], s["token"], s["key"], s["trade_ms"]
        self.db.execute(
            """INSERT INTO sale_clock VALUES(?,?,?) ON CONFLICT(slug,token) DO UPDATE
                          SET at_ms=MAX(at_ms,excluded.at_ms)""",
            (slug, token, at),
        )
        for pending in self.db.execute(
            """SELECT * FROM signals WHERE slug=? AND token=?
              AND side='BUY' AND state='PENDING' AND trade_ms<=?""",
            (slug, token, at),
        ).fetchall():
            self._skip(pending, now, "模拟入场前已看到钱包卖出同一份额")
        pos = self.db.execute(
            """SELECT * FROM positions WHERE arm='exit' AND slug=? AND token=?
                 AND opened_ms<? AND closed_ms IS NULL AND exit_key IS NULL""",
            (slug, token, at),
        ).fetchone()
        if not pos:
            self.db.execute("UPDATE signals SET state='REFERENCE' WHERE key=?", (key,))
            return
        # First subsequent leader sale triggers one attempt to liquidate our holding.
        self.db.execute(
            "UPDATE positions SET exit_key=? WHERE arm='exit' AND slug=?", (key, slug)
        )
        self._log(
            "exit",
            slug,
            s["seen_ms"],
            "EXIT_SIGNAL",
            "钱包首次卖出同一份额，尝试卖出全部模拟持仓",
            token=token,
            side=pos["outcome"],
            px=s["price"],
            key=key,
        )
        if now - at > SIGNAL_MS:
            self._skip(s, now, "卖出公开时已超过30秒，继续持有至官方结算")

    def jobs(self, now_ms):
        with self.db:
            self._expire(now_ms)
        jobs = {}
        rows = self.db.execute(
            """SELECT s.slug,s.cond,s.token FROM signals s WHERE s.state='PENDING'
                UNION SELECT p.slug,m.cond,p.token FROM positions p JOIN markets m USING(slug)
                WHERE p.closed_ms IS NULL AND m.official IS NULL AND m.end*1000>?""",
            (now_ms,),
        )
        for r in rows:
            job = jobs.setdefault(
                (r["slug"], r["cond"]),
                {"slug": r["slug"], "condition": r["cond"], "tokens": []},
            )
            job["tokens"].append(r["token"])
        return list(jobs.values())

    def _budget(self, event):
        budgets = []
        for arm in ARMS:
            cash = self.db.execute(
                "SELECT cash FROM accounts WHERE arm=?", (arm,)
            ).fetchone()[0]
            row = self.db.execute(
                """SELECT coalesce(sum(basis),0) AS total,
                        coalesce(sum(CASE WHEN m.event=? THEN basis END),0) AS correlated
                        FROM positions p JOIN markets m USING(slug) WHERE p.arm=? AND closed_ms IS NULL""",
                (event, arm),
            ).fetchone()
            budgets.extend(
                [cash, TOTAL_CAP - row["total"], EVENT_CAP - row["correlated"]]
            )
        return max(0, min(STAKE, *budgets))

    def _enter(self, s, market, book, now):
        slug, token, key = s["slug"], s["token"], s["key"]
        if self.db.execute(
            "SELECT 1 FROM positions WHERE slug=? LIMIT 1", (slug,)
        ).fetchone():
            self._skip(s, now, "本市场已完成一次配对入场")
            return
        if not book["asks"] or not book["bids"]:
            self._skip(s, now, "缺少有效双边盘口")
            return
        budget = self._budget(market["event"])
        if budget < SCALE:
            self._skip(s, now, "两组可用现金或事件、总持仓额度不足")
            return
        qty, gross, fees = _buy(book, s, budget)
        if qty < book["minimum"] or gross < SCALE:
            self._skip(s, now, "含费价格或深度未满足共同限价、结算上限和最低订单量")
            return
        outcome = market["outcomes"][market["tokens"].index(token)]
        for arm in ARMS:
            self.db.execute(
                "UPDATE accounts SET cash=cash-? WHERE arm=?", (gross + fees, arm)
            )
            self.db.execute(
                """INSERT INTO positions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL)""",
                (
                    arm,
                    slug,
                    token,
                    outcome,
                    now,
                    key,
                    s["band"],
                    qty,
                    gross + fees,
                    qty,
                    gross + fees,
                    0,
                    fees,
                ),
            )
            self._log(
                arm,
                slug,
                now,
                "BUY",
                "两组按同一卖盘等量模拟买入",
                token=token,
                side=outcome,
                px=gross * SCALE // qty,
                qty=qty,
                amount=gross + fees,
                fee=fees,
                key=key,
            )
        self.db.execute("UPDATE signals SET state='FILLED' WHERE key=?", (key,))

    def _exit(self, s, book, now):
        slug, key = s["slug"], s["key"]
        p = self.db.execute(
            "SELECT * FROM positions WHERE arm='exit' AND slug=? AND exit_key=?",
            (slug, key),
        ).fetchone()
        if p is None or p["closed_ms"] is not None:
            self._skip(s, now, "该模拟持仓已关闭")
            return
        remaining = p["qty"] // LOT * LOT
        if remaining < book["minimum"]:
            self._skip(s, now, "剩余份额不足最低挂单量，等待官方结算")
            return
        qty = gross = fees = 0
        for px, shown in book["bids"]:
            used = self.db.execute(
                "SELECT qty FROM consumed WHERE slug=? AND price=?", (slug, px)
            ).fetchone()
            available = max(0, shown - (used[0] if used else 0))
            take = min(remaining, available) // LOT * LOT
            if not take:
                continue
            fee = fee_for(take, px, book["fee"])
            proceeds = px * take // SCALE
            if proceeds <= fee:
                continue
            qty += take
            gross += proceeds
            fees += fee
            remaining -= take
            self.db.execute(
                """INSERT INTO consumed VALUES(?,?,?) ON CONFLICT(slug,price)
                        DO UPDATE SET qty=qty+excluded.qty""",
                (slug, px, take),
            )
            if not remaining:
                break
        if not qty:
            return
        left = p["qty"] - qty
        # Release proportionate cost basis from remaining inventory on each partial sale.
        basis = p["basis"] * left // p["qty"]
        self.db.execute(
            """UPDATE positions SET qty=?,basis=?,net_receipts=net_receipts+?,fees=fees+?,
                         closed_ms=?,closed_by=? WHERE arm='exit' AND slug=?""",
            (
                left,
                basis,
                gross - fees,
                fees,
                now if not left else None,
                "WALLET_SELL" if not left else None,
                slug,
            ),
        )
        self.db.execute(
            "UPDATE accounts SET cash=cash+? WHERE arm='exit'", (gross - fees,)
        )
        self._log(
            "exit",
            slug,
            now,
            "SELL",
            "按观察后的可见买盘模拟卖出"
            if not left
            else "买盘仅支持部分卖出，余量继续核对",
            token=p["token"],
            side=p["outcome"],
            px=gross * SCALE // qty,
            qty=qty,
            amount=gross - fees,
            fee=fees,
            key=key,
        )
        if not left:
            self.db.execute("UPDATE signals SET state='FILLED' WHERE key=?", (key,))

    def process(self, market, books, now_ms):
        slug, tokens = market["slug"], market["tokens"]
        outcomes = market["outcomes"]
        if (
            len(tokens) != 2
            or len(set(tokens)) != 2
            or len(outcomes) != 2
            or len(set(outcomes)) != 2
            or not all(tokens)
            or not all(outcomes)
            or not market["event"]
            or not market["condition"]
        ):
            raise ValueError("缺少已核实的二元市场、选项或父事件")
        normalized = {token: _book(books.get(token), now_ms) for token in tokens}
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO markets VALUES(?,?,?,?,?,?,NULL)",
                (
                    slug,
                    market["condition"],
                    market["event"],
                    market["title"],
                    market["end"],
                    json.dumps(market),
                ),
            )
            row = self.db.execute(
                "SELECT * FROM markets WHERE slug=?", (slug,)
            ).fetchone()
            if row is None:
                raise ValueError("不同市场共用条件标识")
            saved = json.loads(row["payload"])
            if any(
                saved[k] != market[k]
                for k in ("condition", "event", "tokens", "outcomes")
            ):
                raise ValueError("二元市场的身份、选项或父事件发生变化")
            if row["official"] is not None:
                closed = True
            else:
                # A scheduled end can change on a verified secondary market.
                self.db.execute(
                    "UPDATE markets SET end=?,title=?,payload=? WHERE slug=?",
                    (market["end"], market["title"], json.dumps(market), slug),
                )
                closed = now_ms >= market["end"] * 1000
            self._expire(now_ms)
            for token, book in normalized.items():
                self.db.execute(
                    """INSERT INTO marks VALUES(?,?,?,?) ON CONFLICT(slug,token) DO UPDATE
                        SET source_ms=excluded.source_ms,bid=excluded.bid WHERE excluded.source_ms>=marks.source_ms""",
                    (
                        slug,
                        token,
                        book["source"] if book else now_ms,
                        book["bids"][0][0] if book and book["bids"] else None,
                    ),
                )
            for s in self.db.execute(
                """SELECT * FROM signals WHERE slug=? AND state='PENDING'
                         ORDER BY trade_ms,seen_ms,key""",
                (slug,),
            ).fetchall():
                if (
                    closed
                    or s["cond"] != market["condition"]
                    or s["token"] not in tokens
                ):
                    self._skip(s, now_ms, "市场已停止交易或信号与二元市场标识不匹配")
                    continue
                book = normalized[s["token"]]
                if (
                    not book
                    or not s["seen_ms"] <= book["requested"] <= book["received"]
                    or book["source"] < s["trade_ms"]
                ):
                    continue
                if s["side"] == "BUY":
                    self._enter(s, market, book, now_ms)
                else:
                    self._exit(s, book, now_ms)

    def unsettled(self):
        return [
            json.loads(r[0])
            for r in self.db.execute("""SELECT payload FROM markets m WHERE official IS NULL
                  AND EXISTS(SELECT 1 FROM positions p WHERE p.slug=m.slug AND closed_ms IS NULL)
                  ORDER BY end""")
        ]

    def settle(self, slug, payouts, now_ms):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            m = self.db.execute(
                "SELECT * FROM markets WHERE slug=?", (slug,)
            ).fetchone()
            if not m or m["official"] is not None:
                return False
            market = json.loads(m["payload"])
            if set(payouts) != set(market["tokens"]):
                raise ValueError("官方兑付的代币与持仓市场不匹配")
            payout = {k: Decimal(str(v)) for k, v in payouts.items()}
            if sorted(payout.values()) not in ([0, 1], [Decimal(".5"), Decimal(".5")]):
                raise ValueError("仅接受已确认的二元官方兑付")
            self.db.execute(
                "UPDATE markets SET official=? WHERE slug=?",
                (json.dumps({k: str(v) for k, v in payout.items()}), slug),
            )
            for p in self.db.execute(
                "SELECT * FROM positions WHERE slug=? AND closed_ms IS NULL", (slug,)
            ).fetchall():
                px = units(payout[p["token"]])
                amount = p["qty"] * px // SCALE
                self.db.execute(
                    """UPDATE positions SET qty=0,basis=0,net_receipts=net_receipts+?,
                                   closed_ms=?,closed_by='OFFICIAL' WHERE arm=? AND slug=?""",
                    (amount, now_ms, p["arm"], slug),
                )
                self.db.execute(
                    "UPDATE accounts SET cash=cash+? WHERE arm=?", (amount, p["arm"])
                )
                self._log(
                    p["arm"],
                    slug,
                    now_ms,
                    "SETTLE",
                    "按官方兑付比例结算",
                    token=p["token"],
                    side=p["outcome"],
                    px=px,
                    qty=p["qty"],
                    amount=amount,
                    key=p["entry_key"],
                )
            for s in self.db.execute(
                "SELECT * FROM signals WHERE slug=? AND state='PENDING'", (slug,)
            ).fetchall():
                self._skip(s, now_ms, "官方已结算，信号结束")
        return True

    def snapshot(self, now_ms):
        self.db.execute("BEGIN")
        try:
            return self._snapshot(now_ms)
        finally:
            self.db.rollback()

    def _snapshot(self, now):
        positions = []
        for p in self.db.execute("""SELECT p.*,m.event,m.title,m.end,k.bid,k.source_ms,s.state AS exit_state,
                (SELECT reason FROM log l WHERE l.key=p.exit_key AND l.action='SKIP'
                 ORDER BY l.id DESC LIMIT 1) AS exit_reason
                 FROM positions p JOIN markets m USING(slug) LEFT JOIN marks k USING(slug,token)
                 LEFT JOIN signals s ON s.key=p.exit_key WHERE p.closed_ms IS NULL ORDER BY opened_ms DESC"""):
            bid = (
                p["bid"]
                if (
                    p["source_ms"] is not None
                    and 0 <= now - p["source_ms"] <= BOOK_MS
                    and now < p["end"] * 1000
                )
                else None
            )
            value = p["qty"] * bid // SCALE if bid is not None else None
            positions.append(
                {
                    "arm": p["arm"],
                    "slug": p["slug"],
                    "title": p["title"],
                    "event": p["event"],
                    "outcome": p["outcome"],
                    "token": p["token"],
                    "shares": p["qty"] / SCALE,
                    "basis": p["basis"] / SCALE,
                    "bid": bid / SCALE if bid is not None else None,
                    "value": value / SCALE if value is not None else None,
                    "unrealized": (value - p["basis"]) / SCALE
                    if value is not None
                    else None,
                    "opened_ms": p["opened_ms"],
                    "mark_ms": p["source_ms"] if p["bid"] is not None else None,
                    "exit_state": p["exit_state"],
                    "exit_reason": p["exit_reason"],
                    "exit_pending": p["exit_state"] == "PENDING",
                }
            )
        accounts = []
        bands = []
        for arm in ARMS:
            held = [p for p in positions if p["arm"] == arm]
            basis = round(sum(p["basis"] for p in held), 6)
            missing = sum(p["value"] is None for p in held)
            value = None if missing else sum(p["value"] for p in held)
            cash = (
                self.db.execute(
                    "SELECT cash FROM accounts WHERE arm=?", (arm,)
                ).fetchone()[0]
                / SCALE
            )
            closed = self.db.execute(
                """WITH path AS (
                SELECT *,net_receipts-start_basis AS pnl,
                       SUM(net_receipts-start_basis) OVER (ORDER BY closed_ms,slug ROWS UNBOUNDED PRECEDING) AS bal
                FROM positions WHERE arm=? AND closed_ms IS NOT NULL), peaks AS (
                SELECT *, MAX(bal) OVER (ORDER BY closed_ms,slug ROWS UNBOUNDED PRECEDING) AS peak FROM path)
                SELECT count(*) AS n,coalesce(sum(pnl<0),0) AS losses,coalesce(sum(pnl),0) AS pnl,
                       coalesce(max(max(0,peak)-bal),0) AS dd,avg(closed_ms-opened_ms) AS duration FROM peaks""",
                (arm,),
            ).fetchone()
            trading = self.db.execute(
                """SELECT coalesce(sum(action IN ('BUY','SELL')),0) AS fills,coalesce(sum(fee),0) AS fees,
                      coalesce(sum(action='SKIP'),0) AS skipped FROM log WHERE arm IN ('both',?)""",
                (arm,),
            ).fetchone()
            observations = self.db.execute("""SELECT count(*) AS signals,coalesce(sum(band IS NULL),0) AS outside
                         FROM signals WHERE side='BUY'""").fetchone()
            accounts.append(
                {
                    "id": arm,
                    "initial": INITIAL / SCALE,
                    "cash": cash,
                    "equity": round(cash + value, 6) if value is not None else None,
                    "realized": round(cash + basis - INITIAL / SCALE, 6),
                    "unrealized": round(value - basis, 6)
                    if value is not None
                    else None,
                    "exposure": basis,
                    "missing_marks": missing,
                    "events": len(held) + closed["n"],
                    "open_events": len(held),
                    "settled_events": closed["n"],
                    "settled_pnl": closed["pnl"] / SCALE,
                    "settled_drawdown": closed["dd"] / SCALE,
                    "fees": trading["fees"] / SCALE,
                    "fills": trading["fills"],
                    "signals": observations["signals"] - observations["outside"],
                    "outside_sample": observations["outside"],
                    "skipped": trading["skipped"],
                    "losses": closed["losses"],
                    "avg_hold_seconds": closed["duration"] / 1000
                    if closed["duration"] is not None
                    else None,
                }
            )
            for band in BANDS:
                stats = self.db.execute(
                    """SELECT count(*) AS total,count(closed_ms) AS n,
                      coalesce(sum(CASE WHEN closed_ms IS NOT NULL THEN net_receipts-start_basis END),0) AS pnl
                      FROM positions WHERE arm=? AND band=?""",
                    (arm, band),
                ).fetchone()
                signals = self.db.execute(
                    "SELECT count(*) FROM signals WHERE side='BUY' AND band=?", (band,)
                ).fetchone()[0]
                bands.append(
                    {
                        "arm": arm,
                        "band": band,
                        "signals": signals,
                        "entries": stats["total"],
                        "settled_events": stats["n"],
                        "settled_pnl": stats["pnl"] / SCALE,
                    }
                )
        settlements = [
            {
                "arm": p["arm"],
                "slug": p["slug"],
                "title": p["title"],
                "event": p["event"],
                "settled_ms": p["closed_ms"],
                "pnl": (p["net_receipts"] - p["start_basis"]) / SCALE,
                "fees": p["fees"] / SCALE,
                "holding_seconds": (p["closed_ms"] - p["opened_ms"]) / 1000,
                "closed_by": p["closed_by"],
            }
            for p in self.db.execute("""SELECT p.*,m.title,m.event FROM positions p JOIN markets m USING(slug)
                          WHERE p.closed_ms IS NOT NULL ORDER BY closed_ms DESC,slug DESC,arm LIMIT 100""")
        ]
        comparisons = []
        for r in self.db.execute("""SELECT h.slug,m.title,m.event,h.outcome,s.price,h.opened_ms,
                h.closed_ms AS h_closed,x.closed_ms AS x_closed,h.net_receipts-h.start_basis AS h_pnl,
                x.net_receipts-x.start_basis AS x_pnl
                FROM positions h JOIN positions x ON h.slug=x.slug AND x.arm='exit'
                JOIN markets m ON h.slug=m.slug JOIN signals s ON s.key=h.entry_key
                WHERE h.arm='hold' ORDER BY h.opened_ms DESC,h.slug DESC LIMIT 100"""):
            h, x = r["h_closed"], r["x_closed"]
            status = (
                "CLOSED"
                if h is not None and x is not None
                else ("PARTIAL" if h is not None or x is not None else "OPEN")
            )
            comparisons.append(
                {
                    "slug": r["slug"],
                    "title": r["title"],
                    "event": r["event"],
                    "outcome": r["outcome"],
                    "leader_price": r["price"] / SCALE,
                    "opened_ms": r["opened_ms"],
                    "hold_closed_ms": h,
                    "exit_closed_ms": x,
                    "hold_pnl": r["h_pnl"] / SCALE if h is not None else None,
                    "exit_pnl": r["x_pnl"] / SCALE if x is not None else None,
                    "status": status,
                }
            )
        recent = []
        for r in self.db.execute("""SELECT l.*,s.trade_ms,s.price AS leader,s.seen_ms,m.payload,
                                coalesce(m.event,t.event) AS event,coalesce(m.title,t.title) AS title,t.outcome AS raw_outcome
                         FROM log l LEFT JOIN signals s ON l.key=s.key LEFT JOIN markets m ON m.slug=l.slug
                         LEFT JOIN signal_labels t ON l.key=t.key
                         ORDER BY l.at_ms DESC,l.id DESC LIMIT 100"""):
            name = r["side"]
            if name is None and r["payload"]:
                market = json.loads(r["payload"])
                if r["token"] in market["tokens"]:
                    name = market["outcomes"][market["tokens"].index(r["token"])]
            if name is None:
                name = r["raw_outcome"]
            recent.append(
                {
                    "slug": r["slug"],
                    "title": r["title"],
                    "event": r["event"],
                    "arm": r["arm"],
                    "at_ms": r["at_ms"],
                    "action": r["action"],
                    "reason": r["reason"],
                    "side": name,
                    "token": r["token"],
                    "price": r["price"] / SCALE if r["price"] is not None else None,
                    "shares": r["qty"] / SCALE,
                    "amount": r["amount"] / SCALE,
                    "fee": r["fee"] / SCALE,
                    "key": r["key"],
                    "leader_price": r["leader"] / SCALE
                    if r["leader"] is not None
                    else None,
                    "delay_ms": r["at_ms"] - r["trade_ms"]
                    if r["trade_ms"] is not None and r["action"] in ("BUY", "SELL")
                    else None,
                }
            )
        exposure = self.db.execute("""SELECT p.arm,m.event,sum(p.basis) AS amount FROM positions p JOIN markets m USING(slug)
                  WHERE p.closed_ms IS NULL GROUP BY p.arm,m.event ORDER BY amount DESC""")
        pending = self.db.execute("""SELECT slug,token,side,trade_ms AS at_ms,seen_ms AS observed_ms,
                    CASE side WHEN 'BUY' THEN '等待观察后的有效买入盘口' ELSE '等待可供卖出的新买盘深度' END AS reason FROM signals
                  WHERE state='PENDING' ORDER BY seen_ms DESC LIMIT 100""")
        meta = dict(self.db.execute("SELECT k,v FROM meta"))
        return {
            "mode": "PAPER_ONLY",
            "started_ms": int(meta["started"]),
            "health": json.loads(meta.get("health", "{}")),
            "accounts": accounts,
            "positions": positions,
            "recent": recent,
            "settlements": settlements,
            "bands": bands,
            "comparisons": comparisons,
            "concentration": [
                {"arm": r["arm"], "event": r["event"], "cost": r["amount"] / SCALE}
                for r in exposure
            ],
            "pending": [dict(r) for r in pending],
        }
