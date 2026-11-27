"""Independent, forward-only Paper books for BTC five-minute complete sets."""

from __future__ import annotations

import json
import sqlite3
import time
from decimal import Decimal

from .copy_ledger import LOT, affordable
from .copy_market import fee_for
from .split_settings import DEFAULT_LIMIT, parse_paper_limit
from .tail_market import SCALE, cost, units

INITIAL = 100 * SCALE
DEFAULT_BUDGET = int(DEFAULT_LIMIT * SCALE)
LEGACY_BUDGET = 5 * SCALE
LIMIT = 800_000
BOOK_AGE_MS = 3_000
SIGNAL_AGE_MS = 30_000
CONTINUITY_MS = 15_000
SIDES = ("Up", "Down")
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS accounts(arm TEXT PRIMARY KEY,cash INTEGER NOT NULL CHECK(cash>=0));
INSERT OR IGNORE INTO accounts VALUES('split',100000000),('copy',100000000);
CREATE TABLE IF NOT EXISTS markets(
 slug TEXT PRIMARY KEY,cond TEXT NOT NULL UNIQUE,start INTEGER NOT NULL,end INTEGER NOT NULL,
 up TEXT NOT NULL,down TEXT NOT NULL,winner TEXT);
CREATE TABLE IF NOT EXISTS market_budgets(slug TEXT PRIMARY KEY,amount INTEGER NOT NULL CHECK(amount>0));
CREATE TABLE IF NOT EXISTS holdings(
 arm TEXT,slug TEXT,side TEXT,qty INTEGER NOT NULL CHECK(qty>=0),basis INTEGER NOT NULL CHECK(basis>=0),
 PRIMARY KEY(arm,slug,side));
CREATE TABLE IF NOT EXISTS orders(
 slug TEXT,side TEXT,remaining INTEGER NOT NULL,ahead INTEGER NOT NULL,after_ms INTEGER NOT NULL,
 checked_ms INTEGER NOT NULL,PRIMARY KEY(slug,side));
CREATE TABLE IF NOT EXISTS waiting(slug TEXT PRIMARY KEY, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS marks(
 slug TEXT,side TEXT,bid INTEGER,source_ms INTEGER NOT NULL,PRIMARY KEY(slug,side));
CREATE TABLE IF NOT EXISTS seen(slug TEXT,kind TEXT,key TEXT,PRIMARY KEY(slug,kind,key));
CREATE TABLE IF NOT EXISTS pending(
 slug TEXT,key TEXT,side TEXT,px INTEGER,qty INTEGER,at_ms INTEGER,seen_ms INTEGER,
 PRIMARY KEY(slug,key));
CREATE TABLE IF NOT EXISTS log(
 id INTEGER PRIMARY KEY,arm TEXT,slug TEXT,at_ms INTEGER,action TEXT,side TEXT,price INTEGER,
 qty INTEGER,gross INTEGER,fee INTEGER,reason TEXT,key TEXT,queue INTEGER);
CREATE INDEX IF NOT EXISTS split_log_slug ON log(slug,arm);
CREATE INDEX IF NOT EXISTS split_log_account ON log(arm,action);
CREATE INDEX IF NOT EXISTS split_log_recent ON log(at_ms DESC,id DESC);
CREATE INDEX IF NOT EXISTS held_market ON holdings(slug);
CREATE TABLE IF NOT EXISTS copy_evidence(
 slug TEXT,key TEXT,at_ms INTEGER,observed_ms INTEGER,leader_px INTEGER,
 PRIMARY KEY(slug,key));
CREATE TABLE IF NOT EXISTS results(
 slug TEXT,arm TEXT,settled_ms INTEGER,pnl INTEGER,fees INTEGER,fills INTEGER,
 PRIMARY KEY(slug,arm));
CREATE INDEX IF NOT EXISTS split_results_by_arm ON results(arm,settled_ms,slug);
"""

# Derive each completed event from its evidence rows inside the settlement transaction.
CLOSE_RESULT = """
INSERT OR IGNORE INTO results(slug,arm,settled_ms,pnl,fees,fills)
SELECT slug,arm,MAX(CASE WHEN action='SETTLE' THEN at_ms END),
       SUM(CASE WHEN action IN ('SPLIT','BUY') THEN -gross-fee
                WHEN action IN ('SELL','SETTLE') THEN gross-fee ELSE 0 END),
       SUM(fee),SUM(action IN ('BUY','SELL'))
FROM log WHERE slug=? GROUP BY slug,arm HAVING SUM(action='SETTLE')>0
"""

SETTLED_STATS = """
WITH path AS (
    SELECT fills,pnl,settled_ms,slug,
           SUM(pnl) OVER (ORDER BY settled_ms,slug ROWS UNBOUNDED PRECEDING) AS balance
    FROM results WHERE arm=?
), peaks AS (
    SELECT fills,pnl,balance,
           MAX(balance) OVER (ORDER BY settled_ms,slug ROWS UNBOUNDED PRECEDING) AS peak
    FROM path
)
SELECT count(*) AS settled_events,coalesce(SUM(pnl),0) AS settled_pnl,
       coalesce(MAX(MAX(0,peak)-balance),0) AS settled_drawdown,
       coalesce(SUM(fills=0),0) AS unfilled_events FROM peaks
"""


def _book(book, now):
    if not book:
        return None
    source, received = book["source_ms"], book["received_ms"]
    if not (now - BOOK_AGE_MS <= source <= now and source <= received <= now):
        return None
    bids = sorted(((units(p), units(q)) for p, q in book["bids"]), reverse=True)
    asks = sorted((units(p), units(q)) for p, q in book["asks"])
    if not bids or not asks or bids[0][0] >= asks[0][0]:
        return None
    if any(not 0 < p < SCALE or q <= 0 for p, q in bids + asks):
        return None
    tick, minimum = units(book["tick"]), units(book["min_size"])
    rate = Decimal(str(book["fee_rate"]))
    if (
        not 0 < tick <= SCALE
        or minimum <= 0
        or not rate.is_finite()
        or not 0 <= rate <= 1
    ):
        return None
    return {
        "bids": bids,
        "asks": asks,
        "tick": tick,
        "minimum": minimum,
        "fee": (rate, 1),
        "source": source,
        "received": received,
    }


def _at(row):
    return int(row["at_ms"]) if row.get("at_ms") is not None else int(row["at"]) * 1000


def _queue(book):
    # Lower asks compete for lower-price trades, not for our place in the 80¢ queue.
    return sum(q for p, q in book["asks"] if p == LIMIT)


def _copy_fills(book, budget, quantity, ceiling):
    fills = []
    for px, size in book["asks"]:
        if px > ceiling:
            break
        qty = min(size, quantity, affordable(budget, px, book["fee"])) // LOT * LOT
        if not qty:
            continue
        gross, fee = cost(px, qty), fee_for(qty, px, book["fee"])
        if (gross + fee) * SCALE > ceiling * qty:
            break
        fills.append((qty, gross, fee))
        budget -= gross + fee
        quantity -= qty
    return fills


class SplitLedger:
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

            self.db.execute(
                "INSERT OR IGNORE INTO meta VALUES('paper_limit_micros',?)",
                (str(DEFAULT_BUDGET),),
            )
            # Previous versions assigned $5 to every market, even if its first scan could not enter.
            self.db.execute(
                """INSERT OR IGNORE INTO market_budgets(slug,amount)
                               SELECT slug,? FROM markets""",
                (LEGACY_BUDGET,),
            )

            if self.db.execute(
                "INSERT OR IGNORE INTO meta VALUES('event_results_v1','1')"
            ).rowcount:
                for row in self.db.execute(
                    "SELECT slug FROM markets WHERE winner IS NOT NULL"
                ).fetchall():
                    self.db.execute(CLOSE_RESULT, (row["slug"],))

    def close(self):
        self.db.close()

    def set_paper_limit(self, value):
        amount = parse_paper_limit(value)
        with self.db:
            amount_text = str(int(amount * SCALE))
            self.db.execute(
                """UPDATE meta SET v=? WHERE k='paper_limit_micros' AND v!=?""",
                (amount_text, amount_text),
            )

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
        side=None,
        px=None,
        qty=0,
        gross=0,
        fee=0,
        key=None,
        queue=None,
    ):
        self.db.execute(
            "INSERT INTO log VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?)",
            (arm, slug, now, action, side, px, qty, gross, fee, reason, key, queue),
        )

    def _cash(self, arm):
        return self.db.execute(
            "SELECT cash FROM accounts WHERE arm=?", (arm,)
        ).fetchone()[0]

    def _money(self, arm, delta):
        self.db.execute("UPDATE accounts SET cash=cash+? WHERE arm=?", (delta, arm))

    def _seen(self, slug, kind, key):
        return not self.db.execute(
            "INSERT OR IGNORE INTO seen VALUES(?,?,?)", (slug, kind, key)
        ).rowcount

    def _split(self, market, books, tape_available, now, stake):
        slug = market["slug"]
        if now >= market["start"] * 1000:
            return
        if self.db.execute(
            "SELECT 1 FROM holdings WHERE arm='split' AND slug=?", (slug,)
        ).fetchone():
            return
        if not tape_available:
            reason = "公开主动成交记录未就绪"
        elif not all(books.values()):
            reason = "未取得两边新鲜且有效的双边盘口"
        elif any(book["minimum"] > stake for book in books.values()):
            reason = "本期预算拆出的份额低于盘口最低挂单份额"
        elif any(LIMIT % book["tick"] for book in books.values()):
            reason = "80美分与市场报价步长不符"
        elif any(book["bids"][0][0] >= LIMIT for book in books.values()):
            reason = "买一已到80美分，无法以该价挂出只做市卖单"
        elif self._cash("split") < stake:
            reason = "可用模拟现金不足本期拆仓金额"
        else:
            reason = None
        if reason:
            self.db.execute(
                "INSERT OR REPLACE INTO waiting VALUES(?,?)", (slug, reason)
            )
            return
        self.db.execute("DELETE FROM waiting WHERE slug=?", (slug,))
        self._money("split", -stake)
        self._log(
            "split",
            slug,
            now,
            "SPLIT",
            "开盘前拆出等量涨跌份额",
            qty=stake,
            gross=stake,
        )
        for side, book in books.items():
            ahead = _queue(book)
            self.db.execute(
                "INSERT INTO holdings VALUES('split',?,?,?,?)",
                (slug, side, stake, stake // 2),
            )
            self.db.execute(
                "INSERT INTO orders VALUES(?,?,?,?,?,?)",
                (slug, side, stake, ahead, now, now),
            )
            self._log(
                "split",
                slug,
                now,
                "POST",
                "按限价排队卖出",
                side=side,
                px=LIMIT,
                qty=stake,
                queue=ahead,
            )

    def _maker(self, market, books, tape, now):
        slug = market["slug"]
        orders = self.db.execute(
            "SELECT * FROM orders WHERE slug=? AND remaining>0", (slug,)
        ).fetchall()
        for order in orders:
            side = order["side"]
            book = books[side]
            if book is None or tape is None:
                # Rebuild after an unobservable interval. Never infer fills from price moves.
                self.db.execute(
                    "UPDATE orders SET checked_ms=0 WHERE slug=? AND side=?",
                    (slug, side),
                )
                continue
            if now < order["checked_ms"]:
                continue
            if (
                order["checked_ms"] < self.boot
                or now - order["checked_ms"] > CONTINUITY_MS
            ):
                ahead = max(order["ahead"], _queue(book))
                self.db.execute(
                    "UPDATE orders SET ahead=?,after_ms=?,checked_ms=? WHERE slug=? AND side=?",
                    (ahead, now, now, slug, side),
                )
                self._log(
                    "split",
                    slug,
                    now,
                    "RESET",
                    "恢复观测，重新核对队列并跳过中断区间",
                    side=side,
                    px=LIMIT,
                    qty=order["remaining"],
                    queue=ahead,
                )
                continue
            remaining, ahead = order["remaining"], order["ahead"]
            after_ms = order["after_ms"]
            for trade in tape:
                if not remaining:
                    break
                if trade["token"] != market[side.lower()] or trade["side"] != "BUY":
                    continue
                at = _at(trade)
                if not max(order["after_ms"] + 1, now - SIGNAL_AGE_MS) <= at <= now:
                    continue
                observed_price = units(trade["price"])
                if not trade.get("key") or not LIMIT <= observed_price < SCALE:
                    continue
                qty = units(trade["size"])
                if not qty or self._seen(slug, "tape", trade["key"]):
                    continue
                if observed_price > LIMIT:
                    # Same-token aggressive buys trading through our level prove price
                    # priority; never credit more than the observed trade quantity.
                    ahead = 0
                    after_ms = max(after_ms, at)
                take_ahead = min(ahead, qty)
                ahead -= take_ahead
                filled = min(remaining, qty - take_ahead)
                if not filled:
                    continue
                remaining -= filled
                gross = filled * LIMIT // SCALE
                # Basis is the residual half-dollar allocation of each minted share.
                self.db.execute(
                    "UPDATE holdings SET qty=?,basis=? WHERE arm='split' AND slug=? AND side=?",
                    (remaining, remaining // 2, slug, side),
                )
                self._money("split", gross)
                self._log(
                    "split",
                    slug,
                    now,
                    "SELL",
                    "公开主动买单穿过限价，按本单限价和可证实份额成交"
                    if observed_price > LIMIT
                    else "后续公开主动买单消耗同价排队份额",
                    side=side,
                    px=LIMIT,
                    qty=filled,
                    gross=gross,
                    key=trade["key"],
                    queue=ahead,
                )
            self.db.execute(
                "UPDATE orders SET remaining=?,ahead=?,after_ms=?,checked_ms=? WHERE slug=? AND side=?",
                (remaining, ahead, after_ms, now, slug, side),
            )

    def _copy(self, market, books, leader, now, stake):
        slug = market["slug"]
        # The first executable signal uses this market's one $5 allocation. No adding later.
        if self.db.execute(
            "SELECT 1 FROM holdings WHERE arm='copy' AND slug=?", (slug,)
        ).fetchone():
            return
        for record in leader:
            if record["side"] != "SELL" or not record.get("key"):
                continue
            token, at = record["token"], _at(record)
            if token not in (market["up"], market["down"]) or not self.boot < at <= now:
                continue
            if at < max(now - SIGNAL_AGE_MS, market["start"] * 1000 - 300_000):
                continue
            first_seen = int(record.get("observed_ms", now))
            if not self.boot <= first_seen <= now or at > first_seen:
                continue
            key = record["key"]
            if self._seen(slug, "leader", key):
                continue
            side = "Down" if token == market["up"] else "Up"
            px, qty = units(record["price"]), units(record["size"])
            if not 0 < px < SCALE or not qty:
                continue
            self.db.execute(
                "INSERT INTO pending VALUES(?,?,?,?,?,?,?)",
                (slug, key, side, px, qty, at, first_seen),
            )
            self._log(
                "copy",
                slug,
                first_seen,
                "SIGNAL",
                "观察到对方卖出，等候对边最新卖盘",
                side=side,
                px=SCALE - px,
                key=key,
            )
        pending = self.db.execute(
            "SELECT * FROM pending WHERE slug=? ORDER BY at_ms,seen_ms,key", (slug,)
        ).fetchall()
        for signal in pending:
            side, key = signal["side"], signal["key"]
            book = books[side]
            if signal["seen_ms"] < self.boot or now - signal["at_ms"] > SIGNAL_AGE_MS:
                reason = "信号已过期或采集器已重启"
            elif (
                book is None
                or book["received"] < signal["seen_ms"]
                or book["source"] < signal["at_ms"]
            ):
                continue
            else:
                ceiling = min(SCALE, SCALE - signal["px"] + 10_000)
                fills = _copy_fills(
                    book, min(stake, self._cash("copy")), signal["qty"], ceiling
                )
                shares, gross, fee = (sum(row[i] for row in fills) for i in range(3))
                # An IOC buy must clear the exchange minimum notional and the book's lot minimum.
                if shares >= book["minimum"] and gross >= SCALE:
                    self._money("copy", -gross - fee)
                    self.db.execute(
                        "INSERT INTO holdings VALUES('copy',?,?,?,?)",
                        (slug, side, shares, gross + fee),
                    )
                    self._log(
                        "copy",
                        slug,
                        now,
                        "BUY",
                        "按可见对边卖盘模拟买入，持有至结算",
                        side=side,
                        px=gross * SCALE // shares,
                        qty=shares,
                        gross=gross,
                        fee=fee,
                        key=key,
                    )
                    self.db.execute(
                        "INSERT INTO copy_evidence VALUES(?,?,?,?,?)",
                        (slug, key, signal["at_ms"], signal["seen_ms"], signal["px"]),
                    )
                    for other in self.db.execute(
                        "SELECT side,key FROM pending WHERE slug=? AND key!=?",
                        (slug, key),
                    ).fetchall():
                        self._log(
                            "copy",
                            slug,
                            now,
                            "SKIP",
                            "本期已执行另一笔合格信号",
                            side=other["side"],
                            key=other["key"],
                        )
                    self.db.execute("DELETE FROM pending WHERE slug=?", (slug,))
                    return
                reason = "允许价格内份额或金额不足以达到最低订单要求"
            self.db.execute("DELETE FROM pending WHERE slug=? AND key=?", (slug, key))
            self._log("copy", slug, now, "SKIP", reason, side=side, key=key)

    def process(self, market, books, tape, leader, now_ms):
        if market["end"] != market["start"] + 300 or market["up"] == market["down"]:
            raise ValueError("需要 BTC 五分钟涨跌市场及两个不同的份额标识")
        expected = (
            market["condition"],
            market["start"],
            market["end"],
            market["up"],
            market["down"],
        )
        slug = market["slug"]
        if (
            now_ms < self.boot
            or not (market["start"] - 300) * 1000 <= now_ms < market["end"] * 1000
        ):
            return
        normalized = {
            side: _book(books.get(market[side.lower()]), now_ms) for side in SIDES
        }
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO markets VALUES(?,?,?,?,?,?,NULL)",
                (slug, *expected),
            )
            row = self.db.execute(
                "SELECT cond,start,end,up,down,winner FROM markets WHERE slug=?",
                (slug,),
            ).fetchone()
            if row is None or tuple(row)[:5] != expected:
                raise ValueError("市场标识发生冲突")
            if row["winner"] is not None:
                return
            self.db.execute(
                """INSERT OR IGNORE INTO market_budgets SELECT ?,CAST(v AS INTEGER)
                               FROM meta WHERE k='paper_limit_micros'""",
                (slug,),
            )
            stake = self.db.execute(
                "SELECT amount FROM market_budgets WHERE slug=?", (slug,)
            ).fetchone()[0]
            for side, book in normalized.items():
                self.db.execute(
                    """INSERT INTO marks VALUES(?,?,?,?) ON CONFLICT(slug,side) DO UPDATE
                        SET bid=excluded.bid,source_ms=excluded.source_ms WHERE excluded.source_ms>=marks.source_ms""",
                    (
                        slug,
                        side,
                        book["bids"][0][0] if book else None,
                        book["source"] if book else now_ms,
                    ),
                )
            for missed in self.db.execute(
                "SELECT w.* FROM waiting w JOIN markets m USING(slug) WHERE m.start*1000<=?",
                (now_ms,),
            ).fetchall():
                self._log(
                    "split",
                    missed["slug"],
                    now_ms,
                    "SKIP",
                    "开盘前未能拆仓，最后一次检查：" + missed["reason"],
                )
                self.db.execute("DELETE FROM waiting WHERE slug=?", (missed["slug"],))
            self._split(market, normalized, tape is not None, now_ms, stake)
            self._maker(
                market,
                normalized,
                sorted(tape, key=lambda r: (_at(r), units(r["price"])))
                if tape is not None
                else None,
                now_ms,
            )
            self._copy(market, normalized, sorted(leader or [], key=_at), now_ms, stake)
            for signal in self.db.execute(
                """
                SELECT p.* FROM pending p JOIN markets m USING(slug) WHERE m.end*1000<=?
            """,
                (now_ms,),
            ).fetchall():
                self._log(
                    "copy",
                    signal["slug"],
                    now_ms,
                    "SKIP",
                    "本期已收盘，信号失效",
                    side=signal["side"],
                    key=signal["key"],
                )
                self.db.execute(
                    "DELETE FROM pending WHERE slug=? AND key=?",
                    (signal["slug"], signal["key"]),
                )

    def unsettled(self):
        return [
            dict(r)
            for r in self.db.execute("""SELECT slug,cond AS 'condition',start,end,up,down
            FROM markets WHERE winner IS NULL AND EXISTS(SELECT 1 FROM holdings h WHERE h.slug=markets.slug)
            ORDER BY end""")
        ]

    def settle(self, slug, winner, now_ms):
        if winner not in (*SIDES, "Void"):
            raise ValueError("仅接受已核实的官方结果")
        with self.db:
            # Claim finalization in the same write transaction as the payouts.
            claimed = self.db.execute(
                """UPDATE markets SET winner=? WHERE slug=? AND winner IS NULL
                                          AND end*1000<=?""",
                (winner, slug, now_ms),
            ).rowcount
            if not claimed:
                return False
            for h in self.db.execute(
                "SELECT * FROM holdings WHERE slug=?", (slug,)
            ).fetchall():
                px = (
                    SCALE // 2 if winner == "Void" else SCALE * int(h["side"] == winner)
                )
                gross = h["qty"] * px // SCALE
                self._money(h["arm"], gross)
                self._log(
                    h["arm"],
                    slug,
                    now_ms,
                    "SETTLE",
                    "按官方结果兑付",
                    side=h["side"],
                    px=px,
                    qty=h["qty"],
                    gross=gross,
                )
            self.db.execute(CLOSE_RESULT, (slug,))
            self.db.execute("UPDATE holdings SET qty=0,basis=0 WHERE slug=?", (slug,))
            self.db.execute("DELETE FROM orders WHERE slug=?", (slug,))
            for pending in self.db.execute(
                "SELECT side,key FROM pending WHERE slug=?", (slug,)
            ).fetchall():
                self._log(
                    "copy",
                    slug,
                    now_ms,
                    "SKIP",
                    "本期已收盘，信号失效",
                    side=pending["side"],
                    key=pending["key"],
                )
            self.db.execute("DELETE FROM pending WHERE slug=?", (slug,))
        return True

    def snapshot(self, now_ms):
        self.db.execute("BEGIN")
        try:
            return self._snapshot(now_ms)
        finally:
            self.db.rollback()

    def _snapshot(self, now):
        positions, accounts = [], []
        for h in self.db.execute("""SELECT h.*,m.winner,m.end,b.amount AS budget,k.bid,k.source_ms,o.remaining FROM holdings h
                JOIN markets m USING(slug) JOIN market_budgets b USING(slug) LEFT JOIN marks k USING(slug,side) LEFT JOIN orders o
                ON h.arm='split' AND o.slug=h.slug AND o.side=h.side WHERE h.qty>0"""):
            bid = (
                h["bid"]
                if (
                    h["source_ms"] is not None
                    and 0 <= now - h["source_ms"] <= BOOK_AGE_MS
                    and now < h["end"] * 1000
                )
                else None
            )
            value = h["qty"] * bid // SCALE if bid is not None else None
            positions.append(
                {
                    "arm": h["arm"],
                    "slug": h["slug"],
                    "outcome": h["side"],
                    "budget_usd": h["budget"] / SCALE,
                    "shares": h["qty"] / SCALE,
                    "basis": h["basis"] / SCALE,
                    "bid": bid / SCALE if bid is not None else None,
                    "value": value / SCALE if value is not None else None,
                    "unrealized": (value - h["basis"]) / SCALE
                    if value is not None
                    else None,
                    "reserved": h["basis"] / SCALE
                    if h["remaining"] and now < h["end"] * 1000
                    else 0,
                }
            )
        for row in self.db.execute("SELECT * FROM accounts ORDER BY arm DESC"):
            arm, cash = row["arm"], row["cash"] / SCALE
            held = [p for p in positions if p["arm"] == arm]
            basis = round(sum(p["basis"] for p in held), 6)
            missing = sum(p["value"] is None for p in held)
            value = None if missing else sum(p["value"] for p in held)
            open_count = self.db.execute(
                """SELECT count(DISTINCT h.slug) FROM holdings h
                JOIN markets m USING(slug) WHERE h.arm=? AND m.winner IS NULL""",
                (arm,),
            ).fetchone()[0]
            stats = self.db.execute(SETTLED_STATS, (arm,)).fetchone()
            counts = self.db.execute(
                """SELECT coalesce(sum(action IN ('BUY','SELL')),0) AS fills,
                coalesce(sum(action='SIGNAL'),0) AS signals, coalesce(sum(action='SKIP'),0) AS skipped,
                coalesce(sum(fee),0) AS fees FROM log WHERE arm=?""",
                (arm,),
            ).fetchone()
            accounts.append(
                {
                    "id": arm,
                    "initial": INITIAL / SCALE,
                    "cash": cash,
                    "exposure": basis,
                    "reserved": round(sum(p["reserved"] for p in held), 6),
                    "realized": round(cash + basis - INITIAL / SCALE, 6),
                    "unrealized": round(value - basis, 6)
                    if value is not None
                    else None,
                    "equity": round(cash + value, 6) if value is not None else None,
                    "missing_marks": missing,
                    "events": open_count + stats["settled_events"],
                    "open_events": open_count,
                    "settled_events": stats["settled_events"],
                    "settled_pnl": stats["settled_pnl"] / SCALE,
                    "settled_drawdown": stats["settled_drawdown"] / SCALE,
                    "unfilled_events": stats["unfilled_events"]
                    if arm == "split"
                    else None,
                    "fills": counts["fills"],
                    "signals": counts["signals"],
                    "skipped": counts["skipped"],
                    "fees": counts["fees"] / SCALE,
                    "rebates": 0,
                }
            )
        settlements = [
            {**dict(r), "pnl": r["pnl"] / SCALE, "fees": r["fees"] / SCALE}
            for r in self.db.execute(
                """SELECT r.*,b.amount/1000000.0 AS budget_usd FROM results r JOIN market_budgets b USING(slug)
                   ORDER BY settled_ms DESC,slug DESC,arm LIMIT 100"""
            )
        ]
        meta = dict(self.db.execute("SELECT k,v FROM meta"))
        return {
            "started_ms": int(meta["started"]),
            "settings": {"limit_usd": int(meta["paper_limit_micros"]) / SCALE},
            "health": json.loads(meta.get("health", "{}")),
            "accounts": accounts,
            "positions": positions,
            "settlements": settlements,
            "recent": self._recent(),
            "copy_entries": self._recent(copy_only=True),
            "mode": "PAPER_ONLY",
        }

    def _recent(self, copy_only=False):
        recent = []
        selection = "WHERE l.arm='copy' AND l.action='BUY'" if copy_only else ""
        for r in self.db.execute(f"""SELECT l.*,m.start,m.end,b.amount AS budget,x.at_ms AS wallet_ms,x.observed_ms,x.leader_px
                FROM log l JOIN markets m USING(slug) JOIN market_budgets b USING(slug) LEFT JOIN copy_evidence x
                ON l.slug=x.slug AND l.key=x.key AND l.action='BUY'
                                   {selection} ORDER BY l.at_ms DESC,l.id DESC LIMIT 100"""):
            recent.append(
                {
                    "slug": r["slug"],
                    "start": r["start"],
                    "budget_usd": r["budget"] / SCALE,
                    "end": r["end"],
                    "arm": r["arm"],
                    "at_ms": r["at_ms"],
                    "action": r["action"],
                    "side": r["side"],
                    "price": r["price"] / SCALE if r["price"] is not None else None,
                    "shares": r["qty"] / SCALE,
                    "amount": (r["gross"] + r["fee"]) / SCALE,
                    "fee": r["fee"] / SCALE,
                    "reason": r["reason"],
                    "key": r["key"],
                    "queue": r["queue"] / SCALE if r["queue"] is not None else None,
                }
            )
            if r["leader_px"] is not None:
                expected_price = (SCALE - r["leader_px"]) / SCALE
                effective_price = (r["gross"] + r["fee"]) / r["qty"]
                recent[-1].update(
                    leader_price=r["leader_px"] / SCALE,
                    expected_price=expected_price,
                    effective_price=effective_price,
                    price_gap=effective_price - expected_price,
                    delay_ms=r["at_ms"] - r["wallet_ms"],
                    observation_delay_ms=r["observed_ms"] - r["wallet_ms"],
                )
        return recent
