"""Forward-only execution and accounts for the independent BTC 5m TWAP paper strategy."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from dataclasses import dataclass

from .copy_ledger import LOT, affordable
from .copy_market import fee_for
from .split_ledger import BOOK_AGE_MS, _book
from .tail_market import SCALE, cost, units

START_CASH = 1_000 * SCALE
ROUND_CAP = 10 * SCALE
ENTRY_EDGE = 30_000
EXIT_EDGE = 20_000
CONFIRM_MS = 1_000
INTENT_TTL_MS = 10_000
MODEL_AGE_MS = 4_000
SIDES = ("Up", "Down")
SCHEMA = """
CREATE TABLE IF NOT EXISTS wallet(id INTEGER PRIMARY KEY CHECK(id=1),cash INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS rounds(slug TEXT PRIMARY KEY, end_at INTEGER NOT NULL, market TEXT NOT NULL,
 side TEXT, shares INTEGER NOT NULL DEFAULT 0, basis INTEGER NOT NULL DEFAULT 0, winner TEXT,
 at_ms INTEGER NOT NULL DEFAULT 0, pending TEXT, decision TEXT, books TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS twap_held ON rounds(end_at) WHERE shares>0;
CREATE INDEX IF NOT EXISTS twap_recent ON rounds(at_ms DESC);
CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY,slug TEXT NOT NULL,at_ms INTEGER NOT NULL,
 action TEXT NOT NULL,side TEXT NOT NULL,qty INTEGER NOT NULL,gross INTEGER NOT NULL,fee INTEGER NOT NULL,
 pnl INTEGER,p_up REAL,reason TEXT NOT NULL,intent_ms INTEGER,source_ms INTEGER,legs TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS twap_one_entry ON trades(slug) WHERE action='BUY';
CREATE UNIQUE INDEX IF NOT EXISTS twap_one_settlement ON trades(slug) WHERE action='SETTLE';
"""


@dataclass
class Plan:
    action: str
    side: str
    fair: int
    legs: list

    @property
    def qty(self):
        return sum(q for _, q, _, _ in self.legs)

    @property
    def gross(self):
        return sum(g for _, _, g, _ in self.legs)

    @property
    def fee(self):
        return sum(f for _, _, _, f in self.legs)

    @property
    def net(self):
        return self.gross + self.fee if self.action == "BUY" else self.gross - self.fee

    @property
    def edge(self):
        net_price = self.net / self.qty
        return self.fair / SCALE - net_price if self.action == "BUY" else net_price - self.fair / SCALE


def sweep(book, side, fair, buy, cash, max_qty=None, limit=None, *, require_edge=True, entry_edge=None):
    """Take only displayed lots inside the marginal after-fee edge and order limits."""
    entry_edge = ENTRY_EDGE if entry_edge is None else entry_edge
    plan = Plan("BUY" if buy else "SELL", side, fair, [])
    levels = book["asks"] if buy else book["bids"]
    for price, shown in levels:
        if limit is not None and (price > limit if buy else price < limit):
            break
        qty = min(shown, affordable(cash, price, book["fee"])) if buy else shown
        if max_qty is not None:
            qty = min(qty, max_qty)
        qty = qty // LOT * LOT
        if not qty:
            continue
        gross = cost(price, qty) if buy else qty * price // SCALE
        fee = fee_for(qty, price, book["fee"])
        if require_edge and buy and (gross + fee) * SCALE > (fair - entry_edge) * qty:
            break
        if require_edge and not buy and (gross - fee) * SCALE < (fair + EXIT_EDGE) * qty:
            break
        plan.legs.append((price, qty, gross, fee))
        if buy:
            cash -= gross + fee
        if max_qty is not None:
            max_qty -= qty
            if not max_qty:
                break
    if plan.qty < book["minimum"] or (buy and plan.gross < SCALE):
        return None
    return plan


def refreshed_book(raw, previous, now):
    """Track depleted bid liquidity; an unchanged displayed size cannot refill it."""
    book = _book(raw, now)
    if (not book or any(p % book["tick"] for p, _ in book["bids"] + book["asks"])
            or any(len(dict(book[k])) != len(book[k]) for k in ("bids", "asks"))):
        raise ValueError("等待有双边可成交量的新鲜盘口")
    source = book["source"]
    digest = hashlib.sha256(repr((book["bids"], book["asks"], book["minimum"],
                                  book["tick"], book["fee"])).encode()).hexdigest()
    if previous and (source < previous["source"] or (
            source == previous["source"] and digest != previous["digest"])):
        raise ValueError("盘口乱序或同一时间的深度不一致")
    # Store only previously consumed sizes that are still displayed. If liquidity
    # disappears entirely, a later newly displayed order can be used again.
    old_used = previous.get("used", {})
    used = {str(p): min(old_used[str(p)], q) for p, q in book["bids"] if str(p) in old_used}
    state = {"source": source, "digest": digest, "used": used, "bid": book["bids"][0][0]}
    book["bids"] = [(p, q - used.get(str(p), 0)) for p, q in book["bids"]]
    return book, state


def mark(book, shares):
    value = 0
    for px, size in book["bids"]:
        qty = min(size, shares)
        if qty:
            value += qty * px // SCALE - fee_for(qty, px, book["fee"])
            shares -= qty
        if not shares:
            return value
    return None


class TwapLedger:
    def __init__(self, path, *, entry_edge=None):
        self.entry_edge = ENTRY_EDGE if entry_edge is None else entry_edge
        self.round_cap = ROUND_CAP
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO wallet VALUES(1,?)", (START_CASH,))

    def close(self):
        self.db.close()

    def available_entry_budget(self):
        cash = self.db.execute("SELECT cash FROM wallet WHERE id=1").fetchone()[0]
        return min(cash, self.round_cap or 0)

    def observe(self, market, books, model, now_ms):
        start, end, slug = market["start"], market["end"], market["slug"]
        if not start * 1000 <= now_ms < end * 1000 or end != start + 300:
            return
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("INSERT OR IGNORE INTO rounds(slug,end_at,market) VALUES(?,?,?)",
                            (slug, end, json.dumps(market)))
            row = self.db.execute("SELECT * FROM rounds WHERE slug=?", (slug,)).fetchone()
            if now_ms <= row["at_ms"] or row["winner"]:
                return
            recorded = json.loads(row["market"])
            if any(market[k] != recorded[k] for k in ("condition", "up", "down", "start", "end")):
                raise ValueError("市场标识与该场账本不符")
            pending = json.loads(row["pending"]) if row["pending"] else None
            states = json.loads(row["books"])
            parsed = {}
            reason = ""
            try:
                for side in SIDES:
                    b, s = refreshed_book(books.get(market[side.lower()]), states.get(side, {}), now_ms)
                    parsed[side], states[side] = b, s
            except (KeyError, ValueError, TypeError, ArithmeticError, AttributeError):
                reason = "等待两侧新鲜且可核对的盘口"
            model = {k: v for k, v in (model or {}).items() if (
                isinstance(v, (str, int)) or (isinstance(v, float) and math.isfinite(v))
            )} if isinstance(model, dict) else {}
            p = model.get("p_up")
            stamp = model.get("as_of_ms")
            if (type(p) not in (int, float) or not math.isfinite(p) or not 0 <= p <= 1
                    or not isinstance(stamp, (int, float)) or not start * 1000 <= stamp <= now_ms
                    or now_ms - stamp > MODEL_AGE_MS or (model or {}).get("reason")):
                p = None
                reason = (model or {}).get("reason") or "等待经核对的新鲜 TWAP 概率"
            shares, basis, held = row["shares"], row["basis"], row["side"]
            action = "HOLD" if shares else "WAIT"
            plan = None
            indicative = None
            if not reason and not (held and not shares):
                fair_up = units(p)
                budget = self.available_entry_budget()
                plans = []
                for side in ([held] if shares else SIDES):
                    fair = fair_up if side == "Up" else SCALE - fair_up
                    candidate = sweep(parsed[side], side, fair, not shares, budget,
                                      shares if shares else None, entry_edge=self.entry_edge)
                    if candidate:
                        plans.append(candidate)
                if plans:
                    plan = max(plans, key=lambda x: x.edge)
                else:
                    reason = ("当前净卖价或可卖深度不足，继续持有" if shares else
                              "两侧含费卖价、可成交深度或可用资金未达到入场条件")
                    candidates = [
                        sweep(parsed[side], side, fair_up if side == "Up" else SCALE - fair_up,
                              not shares, budget, shares or None, require_edge=False)
                        for side in ([held] if shares else SIDES)
                    ]
                    indicative = max((c for c in candidates if c), key=lambda c: c.edge, default=None)
            elif held and not shares and not reason:
                reason = "本场已全部卖出"
            if plan is None:
                pending = None
            else:
                book = parsed[plan.side]
                if (not pending or pending["side"] != plan.side or pending["action"] != plan.action
                        or now_ms - pending["at"] > INTENT_TTL_MS):
                    pending = dict(action=plan.action, side=plan.side, at=now_ms,
                                   source=book["source"], limit=plan.legs[-1][0], qty=plan.qty)
                action = plan.action + "_PENDING"
                reason = "等待至少一秒后再次读取盘口并复核优势"
                if (pending["at"] + CONFIRM_MS <= book["received"] <= now_ms
                        and book["source"] > pending["at"] and book["source"] > pending["source"]):
                    buy = plan.action == "BUY"
                    confirmed = sweep(book, plan.side, plan.fair, buy, budget,
                                      pending["qty"], pending["limit"], entry_edge=self.entry_edge)
                    if confirmed:
                        plan, action = confirmed, confirmed.action
                        reason = "含费买价经新盘口确认" if buy else "扣费后卖价高于继续持有概率，经新盘口确认"
                        pnl = None
                        if buy:
                            held, shares, basis = plan.side, plan.qty, plan.net
                        else:
                            released = basis * plan.qty // shares
                            shares, basis, pnl = shares - plan.qty, basis - released, plan.net - released
                            used = states[held]["used"]
                            for px, qty, _, _ in plan.legs:
                                used[str(px)] = used.get(str(px), 0) + qty
                            sold = {px: qty for px, qty, _, _ in plan.legs}
                            book["bids"] = [(px, q - sold.get(px, 0)) for px, q in book["bids"]]
                        self.db.execute("UPDATE wallet SET cash=cash+? WHERE id=1", (-plan.net if buy else plan.net,))
                        self.db.execute("""INSERT INTO trades(slug,at_ms,action,side,qty,gross,fee,pnl,p_up,
                          reason,intent_ms,source_ms,legs) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                          (slug, now_ms, action, held, plan.qty, plan.gross, plan.fee, pnl, p,
                           reason, pending["at"], book["source"], json.dumps(plan.legs)))
                    else:
                        action = "HOLD" if shares else "WAIT"
                        reason = "到达时原委托限价或最低份额无法满足"
                    pending = None
            if shares and held in parsed:
                states[held]["value"] = mark(parsed[held], shares)
            quoted = plan or indicative
            decision = {"slug": slug, "at_ms": now_ms, "action": action, "reason": reason,
                        "side": quoted.side if quoted else held, "p_up": p, "model": model,
                        "price": quoted.net / quoted.qty if quoted else None,
                        "edge": quoted.edge if quoted else None,
                        "pending_until_ms": (min(pending["at"] + INTENT_TTL_MS, end * 1000)
                                             if pending else None)}
            self.db.execute("""UPDATE rounds SET side=?,shares=?,basis=?,at_ms=?,pending=?,books=?,decision=?
                               WHERE slug=?""",
                (held, shares, basis, now_ms, json.dumps(pending) if pending else None,
                 json.dumps(states), json.dumps(decision, ensure_ascii=False, allow_nan=False), slug))

    def unresolved(self, now_ms):
        return [json.loads(r[0]) for r in self.db.execute(
            "SELECT market FROM rounds WHERE shares>0 AND end_at<=? ORDER BY end_at",
            (now_ms // 1000,))]

    def settle(self, market, winner, now_ms):
        if winner not in (*SIDES, "Void") or now_ms < market["end"] * 1000:
            return
        slug = market["slug"]
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT * FROM rounds WHERE slug=?", (slug,)).fetchone()
            if row is None or row["winner"] or not row["shares"]:
                return
            identity = json.loads(row["market"])
            if any(identity[k] != market[k] for k in ("condition", "up", "down", "start", "end")):
                raise ValueError("官方结算市场与持仓市场不符")
            side, qty = row["side"], row["shares"]
            gross = qty // 2 if winner == "Void" else qty if winner == side else 0
            reason = "官方结算结果为 " + winner
            self.db.execute("UPDATE wallet SET cash=cash+? WHERE id=1", (gross,))
            self.db.execute("""INSERT INTO trades(slug,at_ms,action,side,qty,gross,fee,pnl,reason)
                               VALUES(?,?,'SETTLE',?,?,?,0,?,?)""",
                            (slug, now_ms, side, qty, gross, gross - row["basis"], reason))
            decision = json.loads(row["decision"])
            decision.update(action="SETTLE", at_ms=now_ms, side=side, price=gross / qty,
                            edge=None, reason=reason, p_up=None)
            self.db.execute("""UPDATE rounds SET shares=0,basis=0,winner=?,at_ms=?,pending=NULL,
                               decision=? WHERE slug=?""", (winner, now_ms, json.dumps(decision), slug))

    def snapshot(self, now_ms):
        with self.db:
            self.db.execute("BEGIN")
            cash = self.db.execute("SELECT cash FROM wallet WHERE id=1").fetchone()[0]
            agg = self.db.execute("""SELECT coalesce(sum(fee),0),coalesce(sum(pnl),0),
              count(CASE WHEN action='BUY' THEN 1 END),count(CASE WHEN action='SELL' THEN 1 END),
              count(CASE WHEN action='SETTLE' THEN 1 END) FROM trades""").fetchone()
            observed, entered = self.db.execute("""SELECT count(*), count(b.id)
                FROM rounds r LEFT JOIN trades b ON b.slug=r.slug AND b.action='BUY'
                WHERE r.decision IS NOT NULL AND r.end_at <= ?""", (now_ms // 1000,)).fetchone()
            holdings = self.db.execute("SELECT * FROM rounds WHERE shares>0 ORDER BY end_at DESC").fetchall()
            fills = self.db.execute("SELECT * FROM trades ORDER BY id DESC LIMIT 100").fetchall()
            latest = self.db.execute("""SELECT decision FROM rounds WHERE decision IS NOT NULL
                                      ORDER BY at_ms DESC LIMIT 100""").fetchall()
        positions = []
        total_basis = sum(r["basis"] for r in holdings)
        total_value = 0
        for r in holdings:
            state = json.loads(r["books"]).get(r["side"], {})
            stamp = state.get("source")
            value = state.get("value")
            if (stamp is None or not 0 <= now_ms - stamp <= BOOK_AGE_MS or now_ms >= r["end_at"] * 1000):
                value = None
            total_value = None if value is None or total_value is None else total_value + value
            positions.append(dict(slug=r["slug"], side=r["side"], shares=r["shares"] / SCALE,
                basis=r["basis"] / SCALE, bid=state["bid"] / SCALE if state.get("bid") else None,
                mark_ms=stamp, unrealized=(value-r["basis"]) / SCALE if value is not None else None))
        trades = [dict(slug=r["slug"], at_ms=r["at_ms"], action=r["action"], side=r["side"],
                       shares=r["qty"]/SCALE, price=r["gross"]/r["qty"], gross=r["gross"]/SCALE,
                       fee=r["fee"]/SCALE, pnl=r["pnl"]/SCALE if r["pnl"] is not None else None,
                       p_up=r["p_up"], reason=r["reason"], intent_ms=r["intent_ms"], source_ms=r["source_ms"])
                  for r in fills]
        decisions = [json.loads(r[0]) for r in latest]
        for decision in decisions:
            deadline = decision.get("pending_until_ms")
            if deadline is not None and now_ms >= deadline:
                decision.update(action="HOLD" if decision["action"] == "SELL_PENDING" else "WAIT",
                                at_ms=deadline, pending_until_ms=None, reason="确认窗口已过，模拟委托失效")
        return {"rules": dict(max_per_round=self.round_cap/SCALE if self.round_cap is not None else None,
                              entry_edge=self.entry_edge/SCALE,
                              exit_edge=EXIT_EDGE/SCALE, confirm_ms=CONFIRM_MS),
                "participation": dict(observed_closed=observed, entered_closed=entered),
                "account": dict(initial=START_CASH/SCALE, cash=cash/SCALE, basis=total_basis/SCALE,
                                equity=(cash+total_value)/SCALE if total_value is not None else None,
                                unrealized=(total_value-total_basis)/SCALE if total_value is not None else None,
                                realized=agg[1]/SCALE, fees=agg[0]/SCALE, entries=agg[2],
                                early_exits=agg[3], settlements=agg[4]),
                "positions": positions, "trades": trades, "decisions": decisions}
