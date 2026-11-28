"""Prospective price-only control for the independently researched event markets."""

import json

from .copy_ledger import LOT, affordable
from .copy_market import fee_for
from .event_execution import BOOK_MAX_MS, RECEIPT_MAX_MS, checked_book, mark_value, take_asks
from .independent_event_feed import horizon_band
from .tail_market import SCALE, cost

INITIAL = 100 * SCALE
TARGET = 2 * SCALE
MAX_TICKET = 10 * SCALE
CASH_RESERVE = 20 * SCALE
CATEGORY_CAP = 20 * SCALE
TOTAL_CAP = 80 * SCALE
MIN_ASK, MAX_ASK = 800_000, 970_000
DELAY_MS, RETRY_MS, DEADLINE_MS = 1_000, 3_000, 30_000
CAPACITY_PREFIX = "首个合格报价到达时，"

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
CREATE TABLE IF NOT EXISTS event_price_confirmations(
 event TEXT PRIMARY KEY, attempts INTEGER NOT NULL, next_ms INTEGER NOT NULL);
"""


def display_units(value):
    return f"{value / SCALE:.6f}".rstrip("0").rstrip(".")


class PriceBenchmark:
    def __init__(self, db, start_ms):
        self.db = db
        db.executescript(SCHEMA)
        with db:
            db.execute("INSERT OR IGNORE INTO event_price_run VALUES(1,?)", (start_ms,))
        self.start = db.execute("SELECT start_ms FROM event_price_run").fetchone()[0]

    def _capacity_reason(self, category, minimum, wanted, required):
        exposure, grouped, pnl = self.db.execute("""SELECT
            coalesce(sum(CASE WHEN state='PENDING' THEN reserved WHEN state='OPEN' THEN gross+fee END),0),
            coalesce(sum(CASE WHEN category=? AND state='PENDING' THEN reserved
                              WHEN category=? AND state='OPEN' THEN gross+fee END),0),
            coalesce(sum(CASE WHEN state='SETTLED' THEN payout-gross-fee END),0)
            FROM event_price_orders""", (category, category)).fetchone()
        # Checked inside the same writer transaction as the reservation.
        limits = (
            (f"类别「{category}」剩余", CATEGORY_CAP - grouped),
            ("总持仓额度剩余", TOTAL_CAP - exposure),
            (f"保留 ${CASH_RESERVE / SCALE:g} 后可用现金", INITIAL + pnl - exposure - CASH_RESERVE),
        )
        blocked = [f"{label} ${display_units(max(0, room))}" for label, room in limits if required > room]
        if blocked:
            return (f"{CAPACITY_PREFIX}计划 {display_units(wanted)} 份（盘口最低 {display_units(minimum)} 份），"
                    f"含费需 ${display_units(required)}，" + "，".join(blocked))
        return None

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
        blocked = self._capacity_reason(market["category"], book["minimum"], wanted, reserve)
        state = "MISSED" if blocked else "PENDING"
        reason = blocked or "首次符合，等待独立盘口确认"
        self.db.execute("""INSERT INTO event_price_orders
            (event,condition,token,side,category,market,first_ms,source_ms,limit_px,wanted,reserved,state,reason,completed_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (event, market["condition"], token, market["outcomes"][market["tokens"].index(token)],
             market["category"], json.dumps(market), now, book["source"], limit, wanted, reserve, state, reason,
             now if blocked else None))

    def mark(self, row, book):
        self.db.execute("""UPDATE event_price_orders SET mark_ms=?,mark_value=? WHERE event=? AND state='OPEN'
                          AND (mark_ms IS NULL OR mark_ms<=?)""",
                        (book["source"], mark_value(book, row["qty"]), row["event"], book["source"]))

    def active(self):
        return self.db.execute("""SELECT o.*, coalesce(c.next_ms,0) AS next_ms
                                FROM event_price_orders o LEFT JOIN event_price_confirmations c USING(event)
                                WHERE state IN ('PENDING','OPEN')
                                ORDER BY first_ms,event""").fetchall()

    def start_confirmation(self, condition, token, now):
        # Persist spacing before the network request, even if the process restarts mid-request.
        with self.db:
            result = self.db.execute("""INSERT INTO event_price_confirmations(event,attempts,next_ms)
                SELECT event,1,? FROM event_price_orders WHERE condition=? AND token=? AND state='PENDING'
                AND ? BETWEEN first_ms+? AND first_ms+?
                ON CONFLICT(event) DO UPDATE SET attempts=attempts+1,next_ms=excluded.next_ms
                WHERE event_price_confirmations.next_ms<=?""",
                (now+RETRY_MS,condition,token,now,DELAY_MS,DEADLINE_MS,now))
            return result.rowcount == 1

    def expire(self, now):
        with self.db:
            self.db.execute("""UPDATE event_price_orders SET state='MISSED',reason=CASE WHEN reason LIKE '等待重读 · %'
                               THEN '30 秒内未取得有效确认 · ' || substr(reason,8) ELSE '确认超时，本事件结束尝试' END,completed_ms=?
                               WHERE state='PENDING' AND first_ms<?""", (now, now-DEADLINE_MS))

    def read_book(self, market, token, raw, now, error=None, *, retryable=False):
        """Only the first correctly timed book may decide execution."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT * FROM event_price_orders WHERE condition=? AND token=?",
                                  (market["condition"], token)).fetchone()
            if row is None or row["state"] not in ("PENDING", "OPEN"):
                return
            book = None
            if not error:
                try:
                    # Establish temporal eligibility before looking at price or depth.
                    if row["state"] == "PENDING" and raw:
                        src, req, rec = (raw[k] for k in ("source_ms","requested_ms","received_ms"))
                        if all(type(t) is int for t in (src,req,rec)) and 0 < src <= rec <= now and 0 < req <= rec:
                            if req < row["first_ms"] + DELAY_MS:
                                raise ValueError("确认请求发出过早，本事件结束尝试")
                            if src < row["first_ms"] or src < now-BOOK_MAX_MS or rec < now-RECEIPT_MAX_MS:
                                retryable = True
                                raise ValueError("尚未取得首次信号后的新鲜盘口")
                    book = checked_book(raw, now)
                except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
                    error = "确认盘口无效 · " + str(exc)
            if row["state"] == "OPEN":
                if book:
                    self.mark(row, book)
                return
            due = row["first_ms"] + DELAY_MS
            if now < due and now < market["end"] * 1000:
                return
            qty = gross = fees = 0
            if now > row["first_ms"]+DEADLINE_MS or now >= market["end"] * 1000:
                error = "确认超时或市场到期"
                retryable = False
            if retryable and error and now < row["first_ms"]+DEADLINE_MS:
                self.db.execute("""INSERT INTO event_price_confirmations(event,attempts,next_ms) VALUES(?,1,?)
                    ON CONFLICT(event) DO UPDATE SET next_ms=max(next_ms,excluded.next_ms)""",
                    (row["event"], now+RETRY_MS))
                self.db.execute("UPDATE event_price_orders SET reason=? WHERE event=?",
                                ("等待重读 · "+error, row["event"]))
                return
            if not error and not MIN_ASK <= book["asks"][0][0] <= row["limit_px"]:
                error = "确认卖价超出原限价或低于研究范围，本事件结束尝试"
            if not error:
                qty, gross, fees = take_asks(book, row["reserved"], limit=row["limit_px"], max_qty=row["wanted"])
                if qty < book["minimum"]:
                    error = (f"确认时原限价内可买 {display_units(qty)} 份，"
                             f"盘口最低 {display_units(book['minimum'])} 份")
                elif gross < SCALE:
                    error = f"确认时可成交金额 ${display_units(gross)}，低于最低成交额 $1"
                elif gross + fees >= qty:
                    error = "确认时每份含费成本已达到或超过 $1"
            if error:
                self.db.execute("""UPDATE event_price_orders SET state='MISSED',reason=?,completed_ms=?,arrival_source_ms=?
                                  WHERE event=?""", (error, now, book["source"] if book else None, row["event"]))
                return
            self.db.execute("""UPDATE event_price_orders SET state='OPEN',reason=?,completed_ms=?,arrival_source_ms=?,
                qty=?,gross=?,fee=?,mark_ms=?,mark_value=? WHERE event=?""",
                ("取得信号后的有效盘口，按原限价内实际深度模拟买入", now, book["source"], qty, gross, fees,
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
              count(CASE WHEN state='MISSED' AND reason LIKE ? THEN 1 END) AS budget_skips,
              coalesce(sum(fee),0) AS fees FROM event_price_orders""",
                            (CAPACITY_PREFIX + "%",)).fetchone()
        available = INITIAL + r["realized"] - r["basis"] - r["reserve"]
        risk_room = max(0, min(TOTAL_CAP - r["basis"] - r["reserve"], available - CASH_RESERVE))
        open_positions = []
        marked_open = marked_cost = marked_value = 0
        for row in self.db.execute("""SELECT market,event,side,completed_ms,qty,gross+fee AS basis,mark_ms,
                CASE WHEN mark_ms BETWEEN ? AND ? THEN mark_value END AS value FROM event_price_orders
                WHERE state='OPEN' ORDER BY completed_ms DESC,event""", (now - BOOK_MAX_MS, now)):
            market = json.loads(row["market"])
            basis, value = row["basis"], row["value"]
            if value is not None:
                marked_open += 1
                marked_cost += basis
                marked_value += value
            open_positions.append(dict(title=market["title"], slug=market["slug"], event=row["event"], side=row["side"],
                                       at=row["completed_ms"], shares=row["qty"]/SCALE, cost=basis/SCALE,
                                       mark_ms=row["mark_ms"], value=value/SCALE if value is not None else None,
                                       unrealized=(value-basis)/SCALE if value is not None else None))
        floating = (marked_value-r["basis"])/SCALE if r["opened"]==marked_open else None
        recent = []
        for row in self.db.execute("""SELECT o.*, c.attempts, c.next_ms FROM event_price_orders o
                LEFT JOIN event_price_confirmations c USING(event) ORDER BY first_ms DESC,event LIMIT 20"""):
            market = json.loads(row["market"])
            recent.append(dict(title=market["title"],slug=market["slug"],event=row["event"],side=row["side"],at=row["first_ms"],
                               state=row["state"],reason=row["reason"],limit=row["limit_px"]/SCALE,
                               confirmation_attempts=row["attempts"],
                               next_confirmation_ms=row["next_ms"] if row["state"]=="PENDING" else None,
                               capacity_blocked=row["state"]=="MISSED" and row["reason"].startswith(CAPACITY_PREFIX),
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
                    risk_room=risk_room/SCALE,budget_skips=r["budget_skips"],execution_misses=r["missed"]-r["budget_skips"],
                    confirmation_retry_seconds=RETRY_MS//1000,
                    marked_open=marked_open,marked_cost=marked_cost/SCALE,marked_value=marked_value/SCALE,open_positions=open_positions,
                    fees=r["fees"]/SCALE,nav=None if floating is None else INITIAL/SCALE+r["realized"]/SCALE+floating,
                    recent=recent)
