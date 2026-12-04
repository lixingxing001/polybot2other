"""Independent, forward-only Paper books for BTC five-minute complete sets."""

from __future__ import annotations

import json
import sqlite3
import time
from decimal import Decimal

from .copy_ledger import LOT, affordable
from .copy_market import fee_for
from .split_direction import MAX_AGE_MS, MIN_EDGE, MIN_SAMPLES, lower_probability
from .split_settings import DEFAULT_LIMIT, parse_paper_limit
from .tail_market import SCALE, cost, units

INITIAL = 100 * SCALE
DEFAULT_BUDGET = int(DEFAULT_LIMIT * SCALE)
LEGACY_BUDGET = 5 * SCALE
LIMIT = 800_000
BOOK_AGE_MS = 3_000
BOOK_CLOCK_LEAD_MS = 500
CONTINUITY_MS = 15_000
TRADE_MAX_AGE_MS = 30_000
SIDES = ("Up", "Down")
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS accounts(arm TEXT PRIMARY KEY,cash INTEGER NOT NULL CHECK(cash>=0));
CREATE TABLE IF NOT EXISTS markets(
 slug TEXT PRIMARY KEY,cond TEXT NOT NULL UNIQUE,start INTEGER NOT NULL,end INTEGER NOT NULL,
 up TEXT NOT NULL,down TEXT NOT NULL,winner TEXT);
CREATE TABLE IF NOT EXISTS direction_decisions(slug TEXT PRIMARY KEY,at_ms INTEGER,action TEXT,data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS direction_candidates(
 slug TEXT PRIMARY KEY,side TEXT NOT NULL,price_band INTEGER NOT NULL,at_ms INTEGER NOT NULL,settled_ms INTEGER);
CREATE INDEX IF NOT EXISTS direction_training ON direction_candidates(side,price_band,settled_ms);
CREATE TABLE IF NOT EXISTS market_budgets(slug TEXT PRIMARY KEY,amount INTEGER NOT NULL CHECK(amount>0));
CREATE TABLE IF NOT EXISTS holdings(
 arm TEXT,slug TEXT,side TEXT,qty INTEGER NOT NULL CHECK(qty>=0),basis INTEGER NOT NULL CHECK(basis>=0),
 PRIMARY KEY(arm,slug,side));
CREATE TABLE IF NOT EXISTS orders(
 slug TEXT,side TEXT,remaining INTEGER NOT NULL,ahead INTEGER NOT NULL,after_ms INTEGER NOT NULL,
 checked_ms INTEGER NOT NULL,PRIMARY KEY(slug,side));
CREATE TABLE IF NOT EXISTS recovery_quotes(slug TEXT PRIMARY KEY,side TEXT NOT NULL,canceled_ms INTEGER NOT NULL);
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
CREATE TABLE IF NOT EXISTS copy_flow_quotes(
 slug TEXT PRIMARY KEY,key TEXT NOT NULL,side TEXT NOT NULL,at_ms INTEGER NOT NULL,
 observed_ms INTEGER NOT NULL,quoted_ms INTEGER NOT NULL,anchor INTEGER NOT NULL,
 qty INTEGER NOT NULL,gross INTEGER NOT NULL,fee INTEGER NOT NULL);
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


def book_time_valid(book, now):
    source, received = book["source_ms"], book["received_ms"]
    return (
        now - BOOK_AGE_MS <= source <= now
        and now - BOOK_AGE_MS <= received <= now
        and source - received <= BOOK_CLOCK_LEAD_MS
    )


def _book(book, now):
    if not book or not book_time_valid(book, now):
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
        "source": book["source_ms"],
        "received": book["received_ms"],
    }


def _at(row):
    return int(row["at_ms"]) if row.get("at_ms") is not None else int(row["at"]) * 1000


def wallet_flow(market, records, now):
    """Net change in Up-minus-Down shares visible at one decision, never inventory inferred from a sale."""
    totals = {side: 0 for side in SIDES}
    seconds = {side: set() for side in SIDES}
    transactions = {side: set() for side in SIDES}
    latest, last_receipt, batch = -1, 0, []
    seen = set()
    for r in records:
        at = _at(r)
        observed = r.get("observed_ms", now)
        if not (market["start"] - 300) * 1000 <= at <= observed <= now or at >= market["end"] * 1000:
            continue
        if not r.get("key") or r["key"] in seen or r["token"] not in (market["up"], market["down"]):
            continue
        seen.add(r["key"])
        price, qty = units(r["price"]), units(r["size"])
        if r["side"] not in ("BUY", "SELL") or not 0 < price <= SCALE or qty <= 0:
            continue
        buy = r["side"] == "BUY"
        side = "Up" if (r["token"] == market["up"]) == buy else "Down"
        last_receipt = max(last_receipt, observed)
        totals[side] += qty
        seconds[side].add(at // 1000)
        transactions[side].add(r.get("tx") or r["key"])
        if at // 1000 > latest:
            latest, batch = at // 1000, []
        if at // 1000 == latest:
            batch.append((side, qty, price if buy else SCALE - price, at))
    if not batch:
        return None
    side, other = ("Up", "Down") if totals["Up"] >= totals["Down"] else ("Down", "Up")
    aligned = [r for r in batch if r[0] == side]
    volume = sum(r[1] for r in aligned)
    change = volume - sum(r[1] for r in batch if r[0] == other)
    net = totals[side] - totals[other]
    if not net or totals[side] < 2 * totals[other]:
        reason = "两边成交相抵，同向份额未达反向的两倍"
    elif len(seconds[side]) < 2 or len(transactions[side]) < 2:
        reason = "等待不同秒的第二笔独立同向成交"
    elif change <= 0:
        reason = "最新一秒的净成交没有继续增加该方向敞口"
    else:
        reason = None
    return {"key": f"flow:{latest}", "at": max(r[3] for r in batch), "observed": last_receipt,
            "side": side, "up": totals["Up"], "down": totals["Down"], "reason": reason,
            "anchor": sum(r[1] * r[2] for r in aligned) // volume if volume else 0,
            "quantity": min(net, max(0, change))}


def _queue(book):
    # Lower asks compete for lower-price trades, not for our place in the 80¢ queue.
    return sum(q for p, q in book["asks"] if p == LIMIT)


def _buy_fills(book, budget, ceiling, quantity=None):
    fills = []
    for px, size in book["asks"]:
        if px > ceiling:
            break
        if quantity is not None:
            size = min(size, quantity)
        qty = min(size, affordable(budget, px, book["fee"])) // LOT * LOT
        if not qty:
            continue
        gross, fee = cost(px, qty), fee_for(qty, px, book["fee"])
        if (gross + fee) * SCALE > ceiling * qty:
            break
        fills.append((qty, gross, fee))
        budget -= gross + fee
        if quantity is not None:
            quantity -= qty
            if quantity < LOT:
                break
    return fills


def recovery_fill(book, available, missing):
    """Minimum executable lots that recover the remaining principal after all taker fees."""
    max_lots = available // LOT
    if max_lots * LOT < book["minimum"] or missing <= 0:
        return None

    def proceeds(lots):
        quantity = gross = fees = 0
        for px, shown in book["bids"]:
            take = min(lots - quantity // LOT, shown // LOT) * LOT
            if take:
                gross += take * px // SCALE
                fees += fee_for(take, px, book["fee"])
                quantity += take
            if quantity == lots * LOT:
                break
        return quantity, gross, fees

    qty, gross, fee = proceeds(max_lots)
    if gross - fee < missing or gross < SCALE or qty < book["minimum"]:
        return None
    low = (book["minimum"] + LOT - 1) // LOT
    high = qty // LOT
    while low < high:
        middle = (low + high) // 2
        _, gross, fee = proceeds(middle)
        if gross - fee >= missing and gross >= SCALE:
            high = middle
        else:
            low = middle + 1
    return proceeds(low)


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

            # Old and open markets always finish under the entry rules they first observed.
            latest_end = self.db.execute("SELECT MAX(end) FROM markets").fetchone()[0] or 0
            start = max(latest_end, self.boot // 300_000 * 300)
            self.db.execute("INSERT OR IGNORE INTO meta VALUES('risk_from_start',?)", (str(start),))
            self.risk_from = int(self.db.execute("SELECT v FROM meta WHERE k='risk_from_start'").fetchone()[0])
            self.db.execute("INSERT OR IGNORE INTO meta VALUES('calibration_from_start',?)", (str(start),))
            self.calibration_from = int(self.db.execute(
                "SELECT v FROM meta WHERE k='calibration_from_start'").fetchone()[0])

            if self.db.execute(
                "INSERT OR IGNORE INTO meta VALUES('event_results_v1','1')"
            ).rowcount:
                for row in self.db.execute(
                    "SELECT slug FROM markets WHERE winner IS NOT NULL"
                ).fetchall():
                    self.db.execute(CLOSE_RESULT, (row["slug"],))
            self._configure_accounts()

    def _configure_accounts(self):
        self.db.executemany("INSERT OR IGNORE INTO accounts VALUES(?,?)",
                            [(arm, INITIAL) for arm in ("split", "direction")])
        # Legacy wallet intentions have no cash reserved. Expire them once; open holdings still settle.
        for pending in self.db.execute("SELECT * FROM pending").fetchall():
            self._log("copy", pending["slug"], self.boot, "SKIP", "旧跟单组已停止新增",
                      side=pending["side"], key=pending["key"])
        self.db.execute("DELETE FROM pending")

        # A previous worker can make buys or settle markets during a rollback.
        # Preserve previously selected signals and attach only recorded settlement times.
        self.db.execute("""INSERT OR IGNORE INTO direction_candidates
            SELECT l.slug,l.side,4*(l.gross+l.fee)/l.qty,l.at_ms,NULL
            FROM log l WHERE l.arm='direction' AND l.action='BUY' AND l.qty>0
            AND NOT EXISTS(SELECT 1 FROM direction_candidates c WHERE c.slug=l.slug)
            ORDER BY l.id""")
        self.db.execute("""UPDATE direction_candidates AS c SET settled_ms=e.settled_ms
            FROM (SELECT r.slug,max(r.settled_ms) AS settled_ms FROM results r JOIN markets m USING(slug)
                  WHERE m.winner IS NOT NULL AND r.settled_ms>=m.end*1000 GROUP BY r.slug) AS e
            WHERE e.slug=c.slug AND c.settled_ms IS NULL AND e.settled_ms>=c.at_ms""")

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

    def _split_budget(self, limit, now):
        settled = self.db.execute(
            "SELECT coalesce(sum(pnl),0) FROM results WHERE arm='split' AND settled_ms<=?", (now,)
        ).fetchone()[0]
        return min(limit, limit * max(0, INITIAL + settled) // INITIAL) // LOT * LOT

    def _split(self, market, books, tape_available, now, stake):
        slug = market["slug"]
        if now >= market["start"] * 1000:
            return
        if self.db.execute(
            "SELECT 1 FROM holdings WHERE arm='split' AND slug=?", (slug,)
        ).fetchone():
            return
        configured = stake
        if market["start"] >= self.calibration_from:
            stake = self._split_budget(configured, now)
        if not tape_available:
            reason = "公开主动成交记录未就绪"
        elif not all(books.values()):
            reason = "未取得两边新鲜且有效的双边盘口"
        elif any(book["minimum"] > stake for book in books.values()):
            reason = ("按已结算资金缩量后低于盘口最低挂单份额" if stake < configured
                      else "本期预算拆出的份额低于盘口最低挂单份额")
            reason += (f"（可拆 {stake / SCALE:g} 份，涨侧最低 {books['Up']['minimum'] / SCALE:g} 份，"
                       f"跌侧最低 {books['Down']['minimum'] / SCALE:g} 份）")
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
            "按已结算资金缩量，开盘前拆出等量涨跌份额" if stake < configured else "开盘前拆出等量涨跌份额",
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
                if not max(order["after_ms"] + 1, now - TRADE_MAX_AGE_MS) <= at <= now:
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

    def _recover(self, market, books, now):
        """Cancel the remaining maker ask before crossing a later bid to recoup this split."""
        slug = market["slug"]
        held = dict(self.db.execute("SELECT side,qty FROM holdings WHERE arm='split' AND slug=?", (slug,)))
        if len(held) != 2 or min(held.values()) != 0 or max(held.values()) == 0:
            return
        side = max(held, key=held.get)
        book = books[side]
        if not book:
            return
        canceled = self.db.execute("SELECT canceled_ms FROM recovery_quotes WHERE slug=?", (slug,)).fetchone()
        if canceled and book["source"] <= max(canceled[0], self.boot):
            return
        missing = self.db.execute(
            """SELECT sum(CASE action WHEN 'SPLIT' THEN gross ELSE fee-gross END)
               FROM log WHERE arm='split' AND slug=? AND action IN ('SPLIT','SELL')""", (slug,),
        ).fetchone()[0]
        if missing <= 0:
            return
        qty = held[side]
        fill = recovery_fill(book, qty, missing)
        if not canceled:
            if not fill:
                return
            self.db.execute("DELETE FROM orders WHERE slug=? AND side=?", (slug,side))
            self.db.execute("INSERT INTO recovery_quotes VALUES(?,?,?)", (slug,side,now))
            self._log("split", slug, now, "CANCEL",
                      "一侧已售完，剩余买盘可覆盖成本；先撤卖单，等待下一份盘口复核", side=side)
            return
        if fill:
            sold, gross, fee = fill
            qty -= sold
            self._money("split", gross-fee)
            self.db.execute("UPDATE holdings SET qty=?,basis=? WHERE arm='split' AND slug=? AND side=?",
                            (qty, qty//2, slug, side))
            self._log("split", slug, now, "SELL", "撤单后的新鲜买盘仍足以回收整场本金，按实际深度扣费卖出",
                      side=side, px=gross*SCALE//sold, qty=sold, gross=gross, fee=fee)
        # A resting order loses its old queue position after cancellation.
        if qty >= book["minimum"] and book["bids"][0][0] >= LIMIT:
            if not fill:
                return  # keep watching, never register a marketable quote as maker
        elif qty >= book["minimum"]:
            ahead = _queue(book)
            self.db.execute("INSERT INTO orders VALUES(?,?,?,?,?,?)", (slug,side,qty,ahead,now,now))
            self._log("split", slug, now, "POST", "剩余份额重新按80美分排队", side=side,
                      px=LIMIT, qty=qty, queue=ahead)
        self.db.execute("DELETE FROM recovery_quotes WHERE slug=?", (slug,))

    def _calibration_bound(self, row, price_band, now):
        count, wins = self.db.execute("""SELECT count(*),coalesce(sum(m.winner=c.side),0)
            FROM direction_candidates c JOIN markets m USING(slug)
            WHERE c.side=? AND c.price_band=? AND c.settled_ms<=? AND c.at_ms<?
              AND m.winner IN ('Up','Down')""", (row["side"], price_band, now, now)).fetchone()
        if count >= MIN_SAMPLES:
            bound, kind = lower_probability(wins, count), "lower"
        else:
            # A sparse cohort can rule out a trade only if even its optimistic bound refutes it.
            bound, kind = (1 - lower_probability(count - wins, count) if count else 1.0), "upper"
        row.update(calibration_samples=count, calibration_wins=wins, calibration_price_band=price_band,
                   calibration_bound=bound, calibration_bound_kind=kind)
        return min(row["lower_bound"], bound)

    def _direction(self, market, books, signal, now, stake):
        slug = market["slug"]
        if now < market["start"] * 1000 or self.db.execute(
                "SELECT 1 FROM holdings WHERE arm='direction' AND slug=?", (slug,)).fetchone():
            return
        calibrated = market["start"] >= self.calibration_from
        if calibrated and self.db.execute("SELECT 1 FROM direction_candidates WHERE slug=?", (slug,)).fetchone():
            return
        row = {**signal, "slug": slug, "at_ms": now, "action": "SKIP", "side": None,
               "budget_usd": stake / SCALE}
        reason = signal.get("reason")
        if not reason and not 0 <= now - signal["reference_ms"] <= MAX_AGE_MS:
            reason = "BTC 参考行情已过期"
        if not reason and market["end"] * 1000 - now < 10000:
            reason = "距离收盘不足 10 秒"
        if not reason and ("up_wins" not in signal or signal.get("samples",0) < MIN_SAMPLES):
            reason = "同剩余期限历史样本不足"
        if not reason and not all(books.values()):
            reason = "等待涨跌两侧都有新鲜双边盘口"
        if not reason:
            samples = signal["samples"]
            budget = min(stake, self._cash("direction"))
            candidates = []
            for side in SIDES:
                wins = signal["up_wins"] if side == "Up" else samples - signal["up_wins"]
                book = books[side]
                lower = lower_probability(wins, samples)
                ask = book["asks"][0][0]
                fee_at_ask = fee_for(SCALE, ask, book["fee"])
                edge_at_ask = lower - (ask + fee_at_ask) / SCALE
                ceiling = int((lower - MIN_EDGE) * SCALE)
                fills = _buy_fills(book, budget, ceiling)
                qty, gross, fees = (sum(f[i] for f in fills) for i in range(3))
                risk_budget = budget
                if market["start"] >= self.risk_from and qty:
                    price = (gross + fees) / qty
                    # The full depth-weighted price is a conservative input when reducing size.
                    fraction = max(0.0, (lower - price) / (1 - price)) / 4
                    risk_budget = min(budget, int(self._cash("direction") * fraction))
                    if risk_budget < budget:
                        fills = _buy_fills(book, risk_budget, ceiling)
                        qty, gross, fees = (sum(f[i] for f in fills) for i in range(3))
                enough = qty >= book["minimum"] and gross >= SCALE
                price = (gross + fees) / qty if qty else (ask + fee_at_ask) / SCALE
                candidates.append((enough, lower-price, side, wins, lower, ask, price, qty, gross, fees, edge_at_ask, risk_budget))
            enough, edge, side, wins, lower, ask, price, qty, gross, fees, top_edge, risk_budget = max(candidates)
            row.update(side=side, probability=wins/samples, lower_bound=lower, ask=ask/SCALE,
                       all_in_price=price, edge=edge, risk_budget_usd=risk_budget / SCALE)
            if enough and edge >= MIN_EDGE:
                band = 4 * (gross + fees) // qty
                self.db.execute("INSERT INTO direction_candidates VALUES(?,?,?,?,NULL)", (slug, side, band, now))
                if calibrated:
                    bound = self._calibration_bound(row, band, now)
                    row.update(model_edge=edge, decision_bound=bound, edge=bound-price)
                    if row["edge"] < MIN_EDGE:
                        reason = (f"同方向同价档可成交信号 {row['calibration_wins']}/{row['calibration_samples']} 胜，"
                                  "校准后优势不足 3 个百分点，保留本场观察")
                    elif bound < lower:
                        risk_budget = min(risk_budget, int(self._cash("direction") * (bound-price) / (1-price) / 4))
                        fills = _buy_fills(books[side], risk_budget, int((bound - MIN_EDGE) * SCALE))
                        qty, gross, fees = (sum(f[i] for f in fills) for i in range(3))
                        row["risk_budget_usd"] = risk_budget / SCALE
                        if qty:
                            price = (gross + fees) / qty
                            row.update(all_in_price=price, edge=bound-price)
                        if qty < books[side]["minimum"] or gross < SCALE:
                            reason = "按成交样本校准后，风险预算内达不到最低成交量或金额，保留本场观察"
                if not reason:
                    self._money("direction", -gross-fees)
                    self.db.execute("INSERT INTO holdings VALUES('direction',?,?,?,?)", (slug,side,qty,gross+fees))
                    reason = "历史胜率保守下限高于含费成交价至少 3 个百分点，模拟买入"
                    self._log("direction",slug,now,"BUY",reason,side=side,px=gross*SCALE//qty,
                              qty=qty,gross=gross,fee=fees)
                    row.update(action="BUY", shares=qty/SCALE, fee=fees/SCALE)
            elif top_edge < MIN_EDGE:
                reason = "两侧保守胜率减含费卖价均不足 3 个百分点"
            elif risk_budget < budget:
                reason = "按四分之一凯利缩量后达不到最低成交量或金额"
            else:
                reason = "优势价位内的深度或可用预算达不到最低成交量"
        row["reason"] = reason
        self.db.execute("INSERT OR REPLACE INTO direction_decisions VALUES(?,?,?,?)",
                        (slug, now, row["action"], json.dumps(row, allow_nan=False)))

    def _prepare_market(self, market, books, now_ms):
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
        return normalized, stake

    def process(self, market, books, tape, direction, now_ms):
        with self.db:
            prepared = self._prepare_market(market, books, now_ms)
            if prepared is None:
                return
            normalized, stake = prepared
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
            if market["start"] >= self.risk_from:
                self._recover(market, normalized, now_ms)
            if direction is not None:
                self._direction(market, normalized, direction, now_ms, stake)

    def unsettled(self, *, include_candidates=True, include_flow_quotes=False):
        return [
            dict(r)
            for r in self.db.execute("""SELECT slug,cond AS 'condition',start,end,up,down
            FROM markets WHERE winner IS NULL AND (EXISTS(SELECT 1 FROM holdings h WHERE h.slug=markets.slug)
                OR (? AND EXISTS(SELECT 1 FROM direction_candidates c WHERE c.slug=markets.slug))
                OR (? AND EXISTS(SELECT 1 FROM copy_flow_quotes q WHERE q.slug=markets.slug)))
            ORDER BY end""", (include_candidates, include_flow_quotes))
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
            self.db.execute("UPDATE direction_candidates SET settled_ms=? WHERE slug=?", (now_ms, slug))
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
            self.db.execute("DELETE FROM recovery_quotes WHERE slug=?", (slug,))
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

    def _snapshot(self, now, *, copy_only=False):
        positions, accounts = [], []
        for h in self.db.execute("""SELECT h.*,m.winner,m.end,b.amount AS budget,k.bid,k.source_ms,o.remaining FROM holdings h
                JOIN markets m USING(slug) JOIN market_budgets b USING(slug) LEFT JOIN marks k USING(slug,side) LEFT JOIN orders o
                ON h.arm='split' AND o.slug=h.slug AND o.side=h.side WHERE h.qty>0
                AND (NOT ? OR h.arm='copy')""", (copy_only,)):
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
        for row in self.db.execute("SELECT * FROM accounts WHERE NOT ? OR arm='copy' ORDER BY arm DESC", (copy_only,)):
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
            decisions = self.db.execute("""SELECT count(*), count(*) FILTER (WHERE action='SKIP')
                FROM direction_decisions""").fetchone() if arm == "direction" else None
            policy = {}
            if arm != "copy":
                policy_results = self.db.execute(
                    """SELECT count(*),coalesce(sum(pnl),0) FROM results JOIN markets USING(slug)
                       WHERE arm=? AND start>=?""", (arm, self.risk_from),
                ).fetchone()
                forward = self.db.execute(
                    """SELECT count(*),coalesce(sum(pnl),0) FROM results JOIN markets USING(slug)
                       WHERE arm=? AND start>=?""", (arm, self.calibration_from),
                ).fetchone()
                policy = {
                    "risk_from_start": self.risk_from,
                    "risk_settled": policy_results[0],
                    "risk_pnl": policy_results[1] / SCALE,
                    "calibration_from_start": self.calibration_from,
                    "calibration_settled": forward[0],
                    "calibration_pnl": forward[1] / SCALE,
                }
            accounts.append(
                {
                    "id": arm,
                    **policy,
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
                    "signals": decisions[0] if decisions else counts["signals"],
                    "skipped": decisions[1] if decisions else counts["skipped"],
                    "fees": counts["fees"] / SCALE,
                    "rebates": 0,
                }
            )
        def settlements(archive):
            return [
                {**dict(r), "pnl": r["pnl"] / SCALE, "fees": r["fees"] / SCALE}
                for r in self.db.execute("""SELECT r.*,b.amount/1000000.0 AS budget_usd FROM results r
                    JOIN market_budgets b USING(slug) WHERE (arm='copy')=?
                    ORDER BY settled_ms DESC,slug DESC,arm LIMIT 100""", (archive,))
            ]
        meta = dict(self.db.execute("SELECT k,v FROM meta"))
        limit = int(meta["paper_limit_micros"])
        common = {
            "started_ms": int(meta["started"]),
            "settings": {"limit_usd": limit / SCALE},
            "health": json.loads(meta.get("health", "{}")),
            "mode": "PAPER_ONLY",
        }
        if copy_only:
            return {**common, "resumed_ms": int(meta["copy_resumed_ms"]), "accounts": accounts,
                    "positions": positions, "settlements": settlements(True),
                    "fills": self._recent(archive=True, fills=True),
                    "recent": self._recent(archive=True, fills=False)}
        for item in accounts:
            if item["id"] == "split":
                item["current_split_budget"] = self._split_budget(limit, now) / SCALE
        return {
            **common,
            "accounts": [a for a in accounts if a["id"] != "copy"],
            "positions": [p for p in positions if p["arm"] != "copy"],
            "settlements": settlements(False),
            "archive": {"account": next((a for a in accounts if a["id"] == "copy"), None),
                        "positions": [p for p in positions if p["arm"] == "copy"],
                        "settlements": settlements(True), "recent": self._recent(archive=True)},
            "recent": self._recent(),
            "direction_decisions": [json.loads(r[0]) for r in self.db.execute(
                "SELECT data FROM direction_decisions ORDER BY at_ms DESC LIMIT 100")],
        }

    def _recent(self, archive=False, fills=None):
        recent = []
        for r in self.db.execute("""SELECT l.*,m.start,m.end,b.amount AS budget,
                coalesce(x.at_ms,q.at_ms) AS wallet_ms,coalesce(x.observed_ms,q.observed_ms) AS observed_ms,
                x.leader_px,q.anchor AS flow_anchor
                FROM log l JOIN markets m USING(slug) JOIN market_budgets b USING(slug) LEFT JOIN copy_evidence x
                ON l.slug=x.slug AND l.key=x.key AND l.action='BUY'
                LEFT JOIN copy_flow_quotes q ON l.slug=q.slug AND l.key=q.key AND l.action='BUY'
                                   WHERE (l.arm='copy')=? AND (? IS NULL OR (l.action IN ('BUY','SELL','SETTLE'))=?)
                ORDER BY l.at_ms DESC,l.id DESC LIMIT 100""", (archive, fills, fills)):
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
                    "amount": (r["gross"] + (-r["fee"] if r["action"] == "SELL" else r["fee"])) / SCALE,
                    "fee": r["fee"] / SCALE,
                    "reason": r["reason"],
                    "key": r["key"],
                    "queue": r["queue"] / SCALE if r["queue"] is not None else None,
                }
            )
            if r["flow_anchor"] is not None or r["leader_px"] is not None:
                expected_price = (r["flow_anchor"] if r["flow_anchor"] is not None else SCALE-r["leader_px"]) / SCALE
                effective_price = (r["gross"] + r["fee"]) / r["qty"]
                recent[-1].update(
                    leader_price=r["leader_px"] / SCALE if r["leader_px"] is not None else None,
                    expected_price=expected_price,
                    effective_price=effective_price,
                    price_gap=effective_price - expected_price,
                    delay_ms=r["at_ms"] - r["wallet_ms"],
                    observation_delay_ms=r["observed_ms"] - r["wallet_ms"],
                )
        return recent


class WalletFollowLedger(SplitLedger):
    """The running split tab uses the original wallet book. Retired holdings can still settle."""

    def _configure_accounts(self):
        self.db.execute("INSERT OR IGNORE INTO accounts VALUES('copy',?)", (INITIAL,))
        first_resume = self.db.execute("INSERT OR IGNORE INTO meta VALUES('copy_resumed_ms',?)",
                                       (str(self.boot),)).rowcount
        for order in self.db.execute("SELECT slug,side,remaining FROM orders WHERE remaining>0"):
            self._log("split", order["slug"], self.boot, "CANCEL", "拆分挂卖组停用，撤回剩余模拟卖单",
                      side=order["side"], qty=order["remaining"])
        self.db.execute("DELETE FROM orders")
        self.db.execute("DELETE FROM recovery_quotes")
        self.db.execute("DELETE FROM waiting")
        new_rule = self.db.execute("INSERT OR IGNORE INTO meta VALUES('copy_flow_since_ms',?)",
                                   (str(self.boot),)).rowcount
        if not (first_resume or new_rule):
            return
        for row in self.db.execute("SELECT * FROM pending"):
            self._log("copy", row["slug"], self.boot, "SKIP", "旧版单笔卖出信号到期，等待净方向确认",
                      side=row["side"], key=row["key"])
        self.db.execute("DELETE FROM pending")

    def process(self, market, books, leader, now_ms):
        with self.db:
            expired = self.db.execute(
                """SELECT p.* FROM pending p JOIN markets m USING(slug)
                   WHERE m.end*1000<=? OR p.at_ms<?""", (now_ms, now_ms - TRADE_MAX_AGE_MS)
            ).fetchall()
            for row in expired:
                self._log("copy", row["slug"], now_ms, "SKIP", "跟单信号已过期",
                          side=row["side"], key=row["key"])
                self.db.execute("DELETE FROM pending WHERE slug=? AND key=?", (row["slug"], row["key"]))
            prepared = self._prepare_market(market, books, now_ms)
            if prepared is not None:
                normalized, stake = prepared
                if leader is not None:
                    self._copy(market, normalized, leader, now_ms, stake)

    def unsettled(self):
        return super().unsettled(include_candidates=False, include_flow_quotes=True)

    def _snapshot(self, now):
        data = super()._snapshot(now, copy_only=True)
        checks = self.db.execute("""SELECT count(*),count(m.winner),
            coalesce(sum(CASE m.winner WHEN q.side THEN q.qty WHEN 'Void' THEN q.qty/2
              ELSE 0 END - q.gross - q.fee) FILTER (WHERE m.winner IS NOT NULL),0)
            FROM copy_flow_quotes q JOIN markets m USING(slug)""").fetchone()
        data["net_flow"] = {"since_ms": int(self.db.execute(
            "SELECT v FROM meta WHERE k='copy_flow_since_ms'").fetchone()[0]),
            "quotes": checks[0], "settled": checks[1], "quote_pnl": checks[2] / SCALE}
        return data

    def _copy(self, market, books, leader, now, stake):
        slug = market["slug"]
        if (self.db.execute("SELECT 1 FROM holdings WHERE arm='copy' AND slug=?", (slug,)).fetchone()
                or self.db.execute("SELECT 1 FROM copy_flow_quotes WHERE slug=?", (slug,)).fetchone()):
            return
        flow = wallet_flow(market, leader, now)
        signal = self.db.execute("SELECT * FROM pending WHERE slug=?", (slug,)).fetchone()
        if signal and (not flow or flow["reason"] or flow["key"] != signal["key"] or flow["side"] != signal["side"]):
            self._log("copy", slug, now, "SKIP", "钱包的最新净成交已改变，旧信号失效",
                      side=signal["side"], key=signal["key"])
            self.db.execute("DELETE FROM pending WHERE slug=?", (slug,))
            signal = None
        if not flow or now - flow["at"] > TRADE_MAX_AGE_MS:
            return
        key, side = flow["key"], flow["side"]
        if signal is None:
            if flow["at"] <= self.boot or self._seen(slug, "flow", key):
                return
            volumes = f"偏涨 {flow['up'] / SCALE:g} 份、偏跌 {flow['down'] / SCALE:g} 份"
            if flow["reason"]:
                self._log("copy", slug, now, "SKIP", f"{flow['reason']}（{volumes}）", key=key, side=side)
                return
            self.db.execute("INSERT INTO pending VALUES(?,?,?,?,?,?,?)",
                            (slug, key, side, flow["anchor"], flow["quantity"], flow["at"], flow["observed"]))
            self._log("copy", slug, flow["observed"], "SIGNAL", f"不同秒同向成交已确认（{volumes}）",
                      side=side, key=key, px=flow["anchor"])
            signal = self.db.execute("SELECT * FROM pending WHERE slug=?", (slug,)).fetchone()
        # Late prints can tighten a pending intent, never increase its size or ceiling.
        anchor, quantity = min(signal["px"], flow["anchor"]), min(signal["qty"], flow["quantity"])
        if (anchor, quantity) != (signal["px"], signal["qty"]):
            self.db.execute("UPDATE pending SET px=?,qty=?,seen_ms=? WHERE slug=? AND key=?",
                            (anchor, quantity, flow["observed"], slug, key))
        seen = flow["observed"] if (anchor, quantity) != (signal["px"], signal["qty"]) else signal["seen_ms"]
        book = books[side]
        if book is None or book["received"] < seen or book["source"] < flow["at"]:
            return
        ceiling = min(SCALE, anchor + 10_000)
        fills = _buy_fills(book, stake, ceiling, quantity=quantity)
        qty, gross, fee = (sum(row[i] for row in fills) for i in range(3))
        self.db.execute("DELETE FROM pending WHERE slug=?", (slug,))
        if qty < book["minimum"] or gross < SCALE:
            self._log("copy", slug, now, "SKIP", "确认后的盘口限价内份额或金额不足最低委托要求",
                      side=side, key=key)
            return
        # One observable quote per market, even if the preserved account cannot afford it.
        # This counterfactual never credits the wallet or creates a holding.
        self.db.execute("INSERT INTO copy_flow_quotes VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (slug, key, side, flow["at"], seen, now, anchor, qty, gross, fee))
        cash = self._cash("copy")
        if gross + fee > cash:
            fills = _buy_fills(book, cash, ceiling, quantity=quantity)
            qty, gross, fee = (sum(row[i] for row in fills) for i in range(3))
            if qty < book["minimum"] or gross < SCALE:
                self._log("copy", slug, now, "SKIP", "账户可用现金不足最低委托金额，已记录可成交报价",
                          side=side, key=key)
                return
        self._money("copy", -gross-fee)
        self.db.execute("INSERT INTO holdings VALUES('copy',?,?,?,?)", (slug, side, qty, gross+fee))
        self._log("copy", slug, now, "BUY", "按钱包净方向和可见限价内深度买入，持有至官方结算",
                  side=side, px=gross*SCALE//qty, qty=qty, gross=gross, fee=fee, key=key)
