"""Prospective price-only control for the independently researched event markets."""

import json

from .copy_ledger import LOT, affordable
from .copy_market import fee_for
from .event_execution import BOOK_MAX_MS, checked_book, mark_value, take_asks
from .independent_event_feed import horizon_band
from .tail_market import SCALE, cost

INITIAL = 100 * SCALE
TARGET = 2 * SCALE
MAX_TICKET = 10 * SCALE
CASH_RESERVE = 20 * SCALE
CATEGORY_CAP = 20 * SCALE
TOTAL_CAP = 80 * SCALE
MIN_ASK, MAX_ASK = 800_000, 970_000
DELAY_MS, DEADLINE_MS = 1_000, 30_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS event_price_run(
 id INTEGER PRIMARY KEY CHECK(id=1),start_ms INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS event_price_orders(
 event TEXT PRIMARY KEY,condition TEXT NOT NULL UNIQUE,token TEXT NOT NULL,side TEXT NOT NULL,
 category TEXT NOT NULL,market TEXT NOT NULL,first_ms INTEGER NOT NULL,source_ms INTEGER NOT NULL,
 limit_px INTEGER NOT NULL,wanted INTEGER NOT NULL,reserved INTEGER NOT NULL,
 state TEXT NOT NULL,reason TEXT NOT NULL,completed_ms INTEGER,arrival_source_ms INTEGER,
 qty INTEGER NOT NULL DEFAULT 0,gross INTEGER NOT NULL DEFAULT 0,fee INTEGER NOT NULL DEFAULT 0,
 mark_ms INTEGER,mark_value INTEGER,closed_ms INTEGER,payout INTEGER);
CREATE INDEX IF NOT EXISTS event_price_active ON event_price_orders(state,first_ms);
"""


class PriceBenchmark:
    def __init__(self, db, start_ms):
        self.db = db
        db.executescript(SCHEMA)
        with db:
            db.execute("INSERT OR IGNORE INTO event_price_run VALUES(1,?)", (start_ms,))
        self.start = db.execute("SELECT start_ms FROM event_price_run").fetchone()[0]

    def _remaining(self, category):
        exposure, grouped, pnl = self.db.execute("""SELECT
            coalesce(sum(CASE WHEN state='PENDING' THEN reserved WHEN state='OPEN' THEN gross+fee END),0),
            coalesce(sum(CASE WHEN category=? AND state='PENDING' THEN reserved
                              WHEN category=? AND state='OPEN' THEN gross+fee END),0),
            coalesce(sum(CASE WHEN state='SETTLED' THEN payout-gross-fee END),0)
            FROM event_price_orders""", (category, category)).fetchone()
        return min(MAX_TICKET, INITIAL + pnl - CASH_RESERVE - exposure,
                   TOTAL_CAP - exposure, CATEGORY_CAP - grouped)

    def observe(self, market, token, book, now):
        # Runs in the strict account's observation transaction on new cycles only.
        if now < self.start:
            return
        event = market["event"]
        previous = self.db.execute("SELECT * FROM event_price_orders WHERE event=?", (event,)).fetchone()
        if previous:
            if previous["state"] == "OPEN" and previous["token"] == token and previous["condition"] == market["condition"]:
                self.mark(previous, book)
            return
        limit = book["asks"][0][0]
        if not MIN_ASK <= limit < MAX_ASK or not horizon_band(market["end"] - now // 1000):
            return
        minimum = (book["minimum"] + LOT - 1) // LOT * LOT
        wanted = max(minimum, affordable(TARGET, limit, book["fee"]) // LOT * LOT)
        reserve = cost(limit, wanted) + fee_for(wanted, limit, book["fee"])
        if reserve > MAX_TICKET:
            return
        qty, gross, fee = take_asks(book, reserve, limit=limit, max_qty=wanted)
        if qty != wanted or gross < SCALE or gross + fee >= qty:
            return
        permitted = reserve <= self._remaining(market["category"])
        state = "PENDING" if permitted else "MISSED"
        reason = "首次符合，等待独立盘口确认" if permitted else "首个合格报价到达时，现金、类别或总额度不足"
        self.db.execute("""INSERT INTO event_price_orders
            (event,condition,token,side,category,market,first_ms,source_ms,limit_px,wanted,reserved,state,reason,completed_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (event, market["condition"], token, market["outcomes"][market["tokens"].index(token)],
             market["category"], json.dumps(market), now, book["source"], limit, wanted, reserve, state, reason,
             None if permitted else now))

    def mark(self, row, book):
        self.db.execute("""UPDATE event_price_orders SET mark_ms=?,mark_value=? WHERE event=? AND state='OPEN'
                          AND (mark_ms IS NULL OR mark_ms<=?)""",
                        (book["source"], mark_value(book, row["qty"]), row["event"], book["source"]))

    def active(self):
        return self.db.execute("""SELECT * FROM event_price_orders WHERE state IN ('PENDING','OPEN')
                                ORDER BY first_ms,event""").fetchall()

    def expire(self, now):
        with self.db:
            self.db.execute("""UPDATE event_price_orders SET state='MISSED',reason='确认超时，本事件结束尝试',completed_ms=?
                               WHERE state='PENDING' AND first_ms<?""", (now, now-DEADLINE_MS))

    def read_book(self, market, token, raw, now, error=None):
        """One submitted reread, one final decision. A later cheaper price cannot revive a miss."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT * FROM event_price_orders WHERE condition=? AND token=?",
                                  (market["condition"], token)).fetchone()
            if row is None or row["state"] not in ("PENDING", "OPEN"):
                return
            book = None
            if not error:
                try:
                    book = checked_book(raw, now)
                except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
                    error = "确认盘口无效 · " + str(exc)
            if row["state"] == "OPEN":
                if book:
                    self.mark(row, book)
                return
            due = row["first_ms"] + DELAY_MS
            if now < due:
                return
            qty = gross = fees = 0
            if now > row["first_ms"]+DEADLINE_MS or now >= market["end"] * 1000:
                error = "确认超时或市场到期"
            if not error and raw["requested_ms"] < due:
                error = "确认请求发出过早，本事件结束尝试"
            if not error and book["source"] < row["first_ms"]:
                error = "二次盘口仍是首次信号前的报价，本事件结束尝试"
            if not error and not MIN_ASK <= book["asks"][0][0] <= row["limit_px"]:
                error = "确认卖价超出原限价或低于研究范围，本事件结束尝试"
            if not error:
                qty, gross, fees = take_asks(book, row["reserved"], limit=row["limit_px"], max_qty=row["wanted"])
                if qty < book["minimum"] or gross < SCALE or gross+fees >= qty:
                    error = "确认时原限价内的深度、最低份额或含费价格不合格"
            if error:
                self.db.execute("""UPDATE event_price_orders SET state='MISSED',reason=?,completed_ms=?,arrival_source_ms=?
                                  WHERE event=?""", (error, now, book["source"] if book else None, row["event"]))
                return
            self.db.execute("""UPDATE event_price_orders SET state='OPEN',reason=?,completed_ms=?,arrival_source_ms=?,
                qty=?,gross=?,fee=?,mark_ms=?,mark_value=? WHERE event=?""",
                ("第二次读取盘口，按原限价内实际深度模拟买入", now, book["source"], qty, gross, fees,
                 book["source"], mark_value(book, qty), row["event"]))

    def open_by_condition(self, condition):
        return self.db.execute("SELECT * FROM event_price_orders WHERE condition=? AND state='OPEN'",
                               (condition,)).fetchone()

    def settle(self, row, payouts, now):
        self.db.execute("UPDATE event_price_orders SET state='SETTLED',closed_ms=?,payout=? WHERE event=? AND state='OPEN'",
                        (now, int(payouts[row["token"]] * row["qty"]), row["event"]))

    def summary(self, now):
        r = self.db.execute("""SELECT count(*) AS checked,count(CASE WHEN state='MISSED' THEN 1 END) AS missed,
              count(CASE WHEN state='PENDING' THEN 1 END) AS pending,count(CASE WHEN state='OPEN' THEN 1 END) AS opened,
              count(CASE WHEN state='SETTLED' THEN 1 END) AS settled,
              coalesce(sum(CASE WHEN state='PENDING' THEN reserved END),0) AS reserve,
              coalesce(sum(CASE WHEN state='OPEN' THEN gross+fee END),0) AS basis,
              coalesce(sum(CASE WHEN state='SETTLED' THEN payout-gross-fee END),0) AS realized,
              coalesce(sum(CASE WHEN state='OPEN' AND mark_ms BETWEEN ? AND ? THEN mark_value END),0) AS value,
              count(CASE WHEN state='OPEN' AND mark_ms BETWEEN ? AND ? AND mark_value IS NOT NULL THEN 1 END) AS marked,
              coalesce(sum(fee),0) AS fees FROM event_price_orders""",
                            (now-BOOK_MAX_MS,now,now-BOOK_MAX_MS,now)).fetchone()
        available = INITIAL + r["realized"] - r["basis"] - r["reserve"]
        floating = (r["value"]-r["basis"])/SCALE if r["opened"]==r["marked"] else None
        recent = []
        for row in self.db.execute("SELECT * FROM event_price_orders ORDER BY first_ms DESC,event LIMIT 20"):
            market = json.loads(row["market"])
            recent.append(dict(title=market["title"],slug=market["slug"],event=row["event"],side=row["side"],at=row["first_ms"],
                               state=row["state"],reason=row["reason"],limit=row["limit_px"]/SCALE,
                               shares=row["qty"]/SCALE,cost=(row["gross"]+row["fee"])/SCALE,
                               fee=row["fee"]/SCALE,confirmed=row["completed_ms"],
                               pnl=(row["payout"]-row["gross"]-row["fee"])/SCALE if row["payout"] is not None else None))
        first = self.db.execute("""SELECT market,event,side,completed_ms,qty,gross,fee FROM event_price_orders
            WHERE qty>0 ORDER BY completed_ms,event LIMIT 1""").fetchone()
        first_fill = None
        if first:
            market = json.loads(first["market"])
            first_fill = dict(event=first["event"],title=market["title"],slug=market["slug"],side=first["side"],
                              at=first["completed_ms"],qty=first["qty"]/SCALE,cost=(first["gross"]+first["fee"])/SCALE,
                              price=first["gross"]/first["qty"], fee=first["fee"]/SCALE)
        return dict(start_ms=self.start,first_fill=first_fill, initial=INITIAL/SCALE,checked=r["checked"],missed=r["missed"],pending=r["pending"],
                    open=r["opened"],settled=r["settled"],fills=r["opened"]+r["settled"],reserve=r["reserve"]/SCALE,
                    cost=r["basis"]/SCALE,available=available/SCALE,realized=r["realized"]/SCALE,unrealized=floating,
                    fees=r["fees"]/SCALE,nav=None if floating is None else INITIAL/SCALE+r["realized"]/SCALE+floating,
                    recent=recent)
