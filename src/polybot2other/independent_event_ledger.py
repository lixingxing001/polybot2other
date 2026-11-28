"""Forward-only Paper accounting for independently evaluated event outcomes."""

from __future__ import annotations

import json
import math
import sqlite3
import time
from decimal import Decimal

from .copy_ledger import LOT, affordable
from .copy_market import fee_for
from .independent_event_feed import MIN_EVENTS, MIN_WEEKS
from .tail_market import SCALE, cost, units

STRATEGY = "EVENT_VALUE_PAPER_V2"
INITIAL, STAKE, EVENT_CAP, TOTAL_CAP = (n * SCALE for n in (100, 10, 20, 80))
BOOK_MAX_MS = 30_000
RECEIPT_MAX_MS = 3_000
SCHEMA = """
CREATE TABLE IF NOT EXISTS event_run(
 id INTEGER PRIMARY KEY CHECK(id=1), strategy TEXT NOT NULL, started_ms INTEGER NOT NULL,
 cash INTEGER NOT NULL CHECK(cash>=0));
CREATE TABLE IF NOT EXISTS event_positions(
 condition TEXT PRIMARY KEY,slug TEXT NOT NULL UNIQUE,token TEXT NOT NULL,side TEXT NOT NULL,
 event TEXT NOT NULL,title TEXT NOT NULL,market TEXT NOT NULL,opened_ms INTEGER NOT NULL,
 qty INTEGER NOT NULL,basis INTEGER NOT NULL,fee INTEGER NOT NULL,entry REAL NOT NULL,
 bid REAL,mark_ms INTEGER,mark_value INTEGER,closed_ms INTEGER,payout INTEGER,payout_price REAL);
CREATE TABLE IF NOT EXISTS event_decisions(
 id INTEGER PRIMARY KEY,cycle INTEGER NOT NULL,condition TEXT NOT NULL,token TEXT NOT NULL,
 decision TEXT NOT NULL,detail TEXT NOT NULL,UNIQUE(cycle,condition,token));
CREATE TABLE IF NOT EXISTS event_forecasts(
 event TEXT PRIMARY KEY,condition TEXT NOT NULL,token TEXT NOT NULL,market TEXT NOT NULL,
 decision_id INTEGER NOT NULL UNIQUE,ends INTEGER NOT NULL,probability REAL NOT NULL,
 quote_mid REAL NOT NULL,result REAL,settled_ms INTEGER);
CREATE INDEX IF NOT EXISTS event_forecasts_due ON event_forecasts(ends) WHERE settled_ms IS NULL;
CREATE INDEX IF NOT EXISTS event_buys ON event_decisions(decision,id DESC);
"""


def checked_book(raw, now):
    if not raw:
        raise ValueError("尚无可核对盘口")
    source, received, requested = (raw[k] for k in ("source_ms", "received_ms", "requested_ms"))
    if (
        not all(type(x) is int for x in (source, received, requested))
        or not now - BOOK_MAX_MS <= source <= received <= now
        or not now - RECEIPT_MAX_MS <= received <= now
        or not 0 < requested <= received
    ):
        raise ValueError("盘口时间过旧或无法核对")
    minimum, tick = units(raw["min_size"]), units(raw["tick"])
    rate, exponent = Decimal(str(raw["fee_rate"])), Decimal(str(raw["fee_exponent"]))
    if (
        minimum <= 0
        or not 0 < tick < SCALE
        or not rate.is_finite()
        or not 0 <= rate <= 1
        or not exponent.is_finite()
        or exponent != int(exponent)
        or not 0 <= exponent <= 4
    ):
        raise ValueError("市场费率、价格档位或最小份额无效")
    book = {"source": source, "minimum": minimum, "fee": (rate, int(exponent))}
    for side in ("bids", "asks"):
        levels = [(units(p), units(q)) for p, q in raw[side]]
        if any(not 0 < p < SCALE or p % tick or q <= 0 for p, q in levels) or len(
            {p for p, _ in levels}
        ) != len(levels):
            raise ValueError("盘口档位或深度无效")
        book[side] = sorted(levels, reverse=side == "bids")
    if not book["asks"] or not book["bids"]:
        raise ValueError("缺少双边可交易报价")
    if book["bids"][0][0] >= book["asks"][0][0]:
        raise ValueError("盘口买卖报价交叉")
    return book


def take_asks(book, budget):
    shares = gross = fees = 0
    for px, shown in book["asks"]:
        qty = min(shown, affordable(budget, px, book["fee"])) // LOT * LOT
        if not qty:
            continue
        amount, fee = cost(px, qty), fee_for(qty, px, book["fee"])
        if amount + fee >= qty:
            break
        shares += qty
        gross += amount
        fees += fee
        budget -= amount + fee
    return shares, gross, fees


def mark_value(book, quantity):
    remaining, net = quantity, 0
    for px, depth in book["bids"]:
        qty = min(remaining, depth)
        net += qty * px // SCALE - fee_for(qty, px, book["fee"])
        remaining -= qty
        if remaining == 0:
            return net
    return None


def probability(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value if 0 <= value <= 1 else None


class EventLedger:
    def __init__(self, path, start_ms=None):
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        tables = {
            r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if tables and "event_run" not in tables:
            self.db.close()
            raise ValueError("自主事件盘需要独立账本")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO event_run VALUES(1,?,?,?)",
                (STRATEGY, start_ms if start_ms is not None else int(time.time() * 1000), INITIAL),
            )
        if self.db.execute("SELECT strategy FROM event_run WHERE id=1").fetchone()[0] != STRATEGY:
            self.close()
            raise ValueError("自主事件盘账本身份不符")

    def close(self):
        self.db.close()

    def holdings(self):
        return [
            json.loads(p[0])
            for p in self.db.execute(
                "SELECT market FROM event_positions WHERE closed_ms IS NULL ORDER BY opened_ms"
            )
        ]

    def budget(self, event):
        row = self.db.execute(
            """SELECT coalesce(sum(basis),0),
              coalesce(sum(CASE WHEN event=? THEN basis ELSE 0 END),0)
              FROM event_positions WHERE closed_ms IS NULL""",
            (event,),
        ).fetchone()
        cash = self.db.execute("SELECT cash FROM event_run").fetchone()[0]
        return max(0, min(STAKE, cash, TOTAL_CAP - row[0], EVENT_CAP - row[1]))

    def consider(self, market, token, raw, now_ms, cycle, estimate, issue=None):
        """Quote, evaluate, then fill and store the decision in one writer transaction.

        estimate receives fee-inclusive and raw depth-weighted prices. It performs only
        a local historical calculation and never makes a network call in this transaction.
        """
        cond, slug = market["condition"], market["slug"]
        tokens, outcomes = market["tokens"], market["outcomes"]
        if (
            not cond
            or not slug
            or not market["event"]
            or len(tokens) != 2
            or len(set(tokens)) != 2
            or len(outcomes) != 2
            or token not in tokens
        ):
            raise ValueError("市场或结果份额身份无法核对")
        side = outcomes[tokens.index(token)]
        record = {
            "at": now_ms,
            "slug": slug,
            "condition": cond,
            "title": market["title"],
            "event": market["event"],
            "category": market["category"],
            "token": token,
            "side": side,
            "end": market["end"],
            "decision": "SKIP",
            "reason": None,
            "ask": None,
            "bid": None,
            "effective_price": None,
            "quote_price": None,
            "source_ms": None,
            "p_estimate": None,
            "p_lower": None,
            "edge": None,
            "n": 0,
            "wins": 0,
            "shares": 0.0,
            "cost": 0.0,
            "fee": 0.0,
            "price_band": None,
            "horizon_band": None,
            "weeks": None,
        }
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            prior = self.db.execute(
                "SELECT detail FROM event_decisions WHERE cycle=? AND condition=? AND token=?",
                (cycle, cond, token),
            ).fetchone()
            if prior:
                return json.loads(prior[0])
            position = self.db.execute(
                "SELECT * FROM event_positions WHERE condition=? OR slug=?", (cond, slug)
            ).fetchone()
            book = None
            if not issue:
                try:
                    book = checked_book(raw, now_ms)
                except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
                    issue = str(exc)[:120] or "盘口字段无效"
            if book:
                record.update(
                    ask=book["asks"][0][0] / SCALE,
                    bid=book["bids"][0][0] / SCALE,
                    source_ms=book["source"],
                )
            if position:
                if position["condition"] != cond or position["slug"] != slug:
                    issue = "市场标识与既有账本不符"
                elif position["token"] == token and position["closed_ms"] is None:
                    if book:
                        self.db.execute(
                            """UPDATE event_positions SET bid=?,mark_ms=?,mark_value=?
                              WHERE condition=? AND (mark_ms IS NULL OR mark_ms<=?)""",
                            (
                                record["bid"],
                                book["source"],
                                mark_value(book, position["qty"]),
                                cond,
                                book["source"],
                            ),
                        )
                    issue = issue or "已持有此合约，等待官方结算"
                else:
                    issue = issue or "本市场已入场，本期仅买入一个结果"
            if market["end"] * 1000 <= now_ms:
                issue = issue or "已到市场截止时间"
            budget = self.budget(market["event"])
            if not issue and budget < SCALE:
                issue = "现金、同一事件或总持仓的剩余额度不足"
            if not issue:
                qty, gross, fees = take_asks(book, budget)
                if qty:
                    record.update(effective_price=(gross + fees) / qty, quote_price=gross / qty)
                if qty < book["minimum"] or gross < SCALE:
                    issue = "可成交深度或剩余额度不足以满足最低订单量"
            if not issue:
                result = estimate(record["effective_price"], record["quote_price"])
                for k in ("n", "wins", "price_band", "horizon_band", "weeks"):
                    record[k] = result.get(k, record[k])
                record["p_estimate"] = probability(result.get("p_estimate"))
                record["p_lower"] = probability(result.get("p_lower"))
                lower = record["p_lower"]
                if lower is not None:
                    record["edge"] = lower - record["effective_price"]
                if result.get("allowed") is not True:
                    issue = result.get("reason") or "样本或保守概率未达到入场条件"
                elif (
                    lower is None
                    or record["p_estimate"] is None
                    or lower > record["p_estimate"]
                    or type(record["n"]) is not int
                    or type(record["wins"]) is not int
                    or not 0 <= record["wins"] <= record["n"]
                    or record["n"] == 0
                ):
                    issue = "模型证据不完整，跳过"
                elif lower * qty <= gross + fees or gross + fees >= qty:
                    issue = "扣除费用后缺少正的保守优势"
            if not issue:
                basis = gross + fees
                self.db.execute("UPDATE event_run SET cash=cash-? WHERE id=1", (basis,))
                self.db.execute(
                    """INSERT INTO event_positions(condition,slug,token,side,event,title,market,
                    opened_ms,qty,basis,fee,entry,bid,mark_ms,mark_value) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        cond,
                        slug,
                        token,
                        side,
                        market["event"],
                        market["title"],
                        json.dumps(market),
                        now_ms,
                        qty,
                        basis,
                        fees,
                        gross / qty,
                        record["bid"],
                        book["source"],
                        mark_value(book, qty),
                    ),
                )
                record.update(
                    decision="BUY", shares=qty / SCALE, cost=basis / SCALE, fee=fees / SCALE
                )
            record["reason"] = issue or "历史概率下界超过可成交的含费价格，模拟买入"
            decision = self.db.execute(
                "INSERT INTO event_decisions(cycle,condition,token,decision,detail) VALUES(?,?,?,?,?)",
                (
                    cycle,
                    cond,
                    token,
                    record["decision"],
                    json.dumps(record, ensure_ascii=False, allow_nan=False),
                ),
            )
            if (record["p_estimate"] is not None and record["source_ms"] is not None
                    and record["price_band"] and record["horizon_band"] and record["n"] >= MIN_EVENTS
                    and record["weeks"] is not None and record["weeks"] >= MIN_WEEKS):
                # Freeze one observable, executable opportunity per parent event, even
                # when the price fails the edge test. It has no effect on the account.
                self.db.execute(
                    """INSERT OR IGNORE INTO event_forecasts(event,condition,token,market,decision_id,
                       ends,probability,quote_mid) VALUES(?,?,?,?,?,?,?,?)""",
                    (market["event"], cond, token, json.dumps(market), decision.lastrowid,
                     market["end"], record["p_estimate"], (record["bid"] + record["ask"]) / 2),
                )
        return record

    def forecasts_due(self, now):
        return [json.loads(r[0]) for r in self.db.execute(
            "SELECT market FROM event_forecasts WHERE settled_ms IS NULL AND ends<=?", (now,)
        )]

    def forecast_summary(self):
        row = self.db.execute("""SELECT count(*) AS recorded,
            count(CASE WHEN result IN (0,1) THEN 1 END) AS scored,
            count(CASE WHEN result=.5 THEN 1 END) AS void,
            avg(CASE WHEN result IN (0,1) THEN (probability-result)*(probability-result) END) AS model_brier,
            avg(CASE WHEN result IN (0,1) THEN (quote_mid-result)*(quote_mid-result) END) AS market_brier
            FROM event_forecasts""").fetchone()
        return dict(row)

    def settle(self, market, payouts, now_ms):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            pos = self.db.execute(
                "SELECT * FROM event_positions WHERE condition=? AND closed_ms IS NULL",
                (market["condition"],),
            ).fetchone()
            forecast = self.db.execute(
                "SELECT market,token FROM event_forecasts WHERE condition=? AND settled_ms IS NULL",
                (market["condition"],),
            ).fetchone()
            if pos is None and forecast is None:
                return False
            for record in (pos, forecast):
                if record is None:
                    continue
                saved = json.loads(record["market"])
                if (market["slug"] != saved["slug"] or market["tokens"] != saved["tokens"]
                        or set(saved["tokens"]) != set(payouts)):
                    raise ValueError("官方结算与持仓市场标识不一致")
            prices = {t: Decimal(str(v)) for t, v in payouts.items()}
            if sorted(prices.values()) not in (
                [Decimal(0), Decimal(1)],
                [Decimal(".5"), Decimal(".5")],
            ):
                raise ValueError("尚无完整的官方二元结算价")
            if forecast:
                self.db.execute("UPDATE event_forecasts SET settled_ms=?,result=? WHERE condition=? AND settled_ms IS NULL",
                                (now_ms, float(prices[forecast["token"]]), market["condition"]))
            if pos is None:
                return False
            price = prices[pos["token"]]
            paid = int(price * pos["qty"])
            self.db.execute(
                "UPDATE event_positions SET closed_ms=?,payout=?,payout_price=? WHERE condition=?",
                (now_ms, paid, float(price), pos["condition"]),
            )
            self.db.execute("UPDATE event_run SET cash=cash+? WHERE id=1", (paid,))
            return True

    def snapshot(self, now_ms):
        run = self.db.execute("SELECT * FROM event_run WHERE id=1").fetchone()
        positions, settlements = [], []
        gross_cost = known_value = realized = fees = peak = dd = closed = 0
        for row in self.db.execute(
            "SELECT * FROM event_positions ORDER BY coalesce(closed_ms,opened_ms),condition"
        ):
            r = {
                "slug": row["slug"],
                "title": row["title"],
                "event": row["event"],
                "condition": row["condition"],
                "side": row["side"],
                "token": row["token"],
                "shares": row["qty"] / SCALE,
                "cost": row["basis"] / SCALE,
                "opened_ms": row["opened_ms"],
                "entry_price": row["entry"],
                "fee": row["fee"] / SCALE,
                "end": json.loads(row["market"])["end"],
            }
            fees += row["fee"]
            if row["closed_ms"] is not None:
                pnl = row["payout"] - row["basis"]
                realized += pnl
                peak = max(peak, realized)
                dd = max(dd, peak - realized)
                closed += 1
                settlements.append(
                    {
                        **r,
                        "closed_ms": row["closed_ms"],
                        "payout": row["payout"] / SCALE,
                        "payout_price": row["payout_price"],
                        "net_pnl": pnl / SCALE,
                    }
                )
                continue
            valid = (
                row["mark_ms"] is not None
                and 0 <= now_ms - row["mark_ms"] <= BOOK_MAX_MS
                and row["mark_value"] is not None
            )
            v = row["mark_value"] / SCALE if valid else None
            if valid:
                known_value += row["mark_value"]
            gross_cost += row["basis"]
            positions.append(
                {
                    **r,
                    "bid": row["bid"],
                    "mark_ms": row["mark_ms"],
                    "value": v,
                    "unrealized": (row["mark_value"] - row["basis"]) / SCALE if valid else None,
                }
            )
        marked = sum(r["value"] is not None for r in positions)
        priced = marked == len(positions)
        acc = {
            "id": "event",
            "cash": run["cash"] / SCALE,
            "open_cost": gross_cost / SCALE,
            "realized": realized / SCALE,
            "unrealized": (known_value - gross_cost) / SCALE if priced else None,
            "nav": (run["cash"] + known_value) / SCALE if priced else None,
            "fees": fees / SCALE,
            "fills": closed + len(positions),
            "open_positions": len(positions),
            "settled": closed,
            "settled_drawdown": dd / SCALE,
            "marked_positions": marked,
        }

        def recent(where):
            return [
                json.loads(r[0])
                for r in self.db.execute(
                    "SELECT detail FROM event_decisions " + where + " ORDER BY id DESC LIMIT 60"
                )
            ]

        counts = dict(
            self.db.execute("SELECT decision,count(*) FROM event_decisions GROUP BY decision")
        )
        return {
            "started_ms": run["started_ms"],
            "accounts": [acc],
            "positions": positions,
            "settlements": settlements[-60:][::-1],
            "recent": recent(""),
            "fills": recent("WHERE decision='BUY'"),
            "forward_validation": self.forecast_summary(),
            "counts": {
                "decisions": sum(counts.values()),
                "buys": counts.get("BUY", 0),
                "skips": counts.get("SKIP", 0),
            },
        }
