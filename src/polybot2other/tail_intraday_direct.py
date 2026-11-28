"""Prospective taker-price Paper comparison on qualified daily downside observations."""

from __future__ import annotations

import json
import time
from http.client import HTTPException

from .copy_ledger import LOT, affordable
from .copy_market import fee_for
from .tail_intraday_market import DAYS, ENTRY_GRACE, MAX_PRICE, MIN_EDGE, MIN_PRICE, SELECTION
from .tail_ledger import book_evidence, encode
from .tail_market import BOOK_MAX_AGE_MS, EXPOSURE_CAP, INITIAL, SCALE, STAKE, cost

SCHEMA = """
CREATE TABLE IF NOT EXISTS direct_checks(
 cut INTEGER PRIMARY KEY, end_at INTEGER NOT NULL, strike INTEGER NOT NULL, slug TEXT NOT NULL,
 condition_id TEXT NOT NULL, token TEXT NOT NULL, reason TEXT NOT NULL, receipt TEXT,
 qty INTEGER NOT NULL DEFAULT 0, spent INTEGER NOT NULL DEFAULT 0, fee INTEGER NOT NULL DEFAULT 0,
 settlement TEXT, proceeds INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS direct_one_buy ON direct_checks(end_at) WHERE qty>0;
"""
ERRORS = (OSError, HTTPException, ValueError, TypeError, KeyError, IndexError, ArithmeticError)


def sweep(book, fee, budget, cap, limit, max_shares):
    """Size at displayed ask depth, with the edge and price ceiling checked after fees."""
    legs, qty, spent, charged = [], 0, 0, 0
    blocked = "可见卖盘没有可买份额"
    for px, size in book["asks"]:
        if px > limit:
            blocked = f"卖价 {100*px/SCALE:.3f}¢ 高于委托限价 {100*limit/SCALE:.3f}¢"
            break
        if px < MIN_PRICE or px % book["tick"]:
            raise ValueError("卖价低于 3¢ 或不符合市场价格单位")
        avail = min(size // LOT * LOT, max_shares - qty, affordable(budget - spent, px, fee))
        if avail < LOT:
            continue
        leg_fee = fee_for(avail, px, fee)
        debit = cost(px, avail) + leg_fee
        if debit * SCALE > cap * avail:
            blocked = f"含费买价 {100*debit/avail:.3f}¢ 超过本轮信号上限 {100*cap/SCALE:.3f}¢"
            break
        legs.append([px, avail, leg_fee])
        qty += avail
        spent += debit
        charged += leg_fee
    if not qty:
        raise ValueError(blocked)
    if qty < book["minimum"]:
        raise ValueError(f"限价内仅有 {qty/SCALE:g} 份，市场最少要求 {book['minimum']/SCALE:g} 份")
    if spent - charged < SCALE:
        raise ValueError(f"限价内成交额仅 ${(spent-charged)/SCALE:.2f}，低于本组最小订单 $1")
    return {"qty": qty, "spent": spent, "fee": charged, "legs": legs}


def balances(db):
    used, pnl = db.execute("""
        SELECT coalesce(sum(CASE WHEN proceeds IS NULL THEN spent ELSE 0 END),0),
               coalesce(sum(proceeds-spent),0) FROM direct_checks WHERE qty>0""").fetchone()
    return used, pnl


def compare(db, feed, view, book):
    chosen = view.get("chosen")
    if (view.get("selection_policy") != SELECTION or view.get("reason") or not chosen
            or view.get("samples") != DAYS or not book):
        return
    cut, end = view["cut"], view["end"]
    if db.execute("SELECT 1 FROM direct_checks WHERE cut=?", (cut,)).fetchone():
        return
    used, pnl = balances(db)
    budget = min(STAKE, INITIAL + pnl - used, EXPOSURE_CAP - used)
    cap = min(MAX_PRICE, chosen["hits"] * SCALE // DAYS - MIN_EDGE)
    receipt = {"hits": chosen["hits"], "samples": DAYS, "max_cost_per_share": cap}
    fill = None
    try:
        if db.execute("SELECT 1 FROM direct_checks WHERE end_at=? AND qty>0", (end,)).fetchone():
            raise ValueError("本到期日已有模拟买入")
        if budget <= 0:
            raise ValueError("可用资金或持仓额度不足")
        now_ms = time.time_ns() // 1_000_000
        deadline = min(cut + ENTRY_GRACE, end) * 1000
        if not (cut * 1000 <= book["received_ms"] <= now_ms < deadline
                and -2000 <= now_ms - book["source_ms"] <= BOOK_MAX_AGE_MS):
            raise ValueError("下单前报价已过期")
        fee = feed.fee({"condition_id": chosen["condition"], "token": chosen["token"]})
        receipt.update(first=book_evidence(book), fee_rate=str(fee[0]), fee_exponent=fee[1])
        plan = sweep(book, fee, budget, cap, MAX_PRICE, budget * SCALE // MIN_PRICE)
        receipt["plan"] = plan
        submitted = time.time_ns() // 1_000_000
        if not 0 <= submitted - book["source_ms"] <= BOOK_MAX_AGE_MS or submitted >= deadline:
            raise ValueError("取得费率时本轮报价已过期")
        time.sleep(1)
        second = feed.book(chosen)
        checked = time.time_ns() // 1_000_000
        lead = second["source_ms"] - checked
        if 0 < lead <= 500:
            time.sleep(lead / 1000)
        checked = time.time_ns() // 1_000_000
        receipt.update(submitted_ms=submitted, checked_ms=checked, arrival=book_evidence(second))
        if (not submitted + 1000 <= second["received_ms"] <= checked < deadline
                or not submitted <= second["source_ms"] <= checked
                or second["source_ms"] < book["source_ms"] or not second["bids"]):
            raise ValueError("到达时缺少下单后的新鲜双边盘口")
        fill = sweep(second, fee, budget, cap, plan["legs"][-1][0], plan["qty"])
        receipt["fill"] = fill
        reason = "已按到达时可见卖盘模拟买入"
    except ERRORS as exc:
        reason = str(exc)[:180] if isinstance(exc, ValueError) else f"公开行情读取失败（{type(exc).__name__}）"
    with db:
        db.execute("""INSERT OR IGNORE INTO direct_checks
            (cut,end_at,strike,slug,condition_id,token,reason,receipt,qty,spent,fee)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (cut, end, chosen["strike"], chosen["slug"], chosen["condition"], chosen["token"],
             reason, encode(receipt), *(fill[k] if fill else 0 for k in ("qty", "spent", "fee"))))


def resolve(db, feed, now):
    for row in db.execute("""SELECT * FROM direct_checks WHERE end_at<=?
                          AND qty>0 AND settlement IS NULL ORDER BY cut""", (now,)).fetchall():
        try:
            official = feed.resolution(row)
            if official is None:
                continue
            if (official["condition"] != row["condition_id"] or official["token"] != row["token"]
                    or official["official_status"] != "resolved" or official["payout"] not in (0, SCALE // 2, SCALE)):
                raise ValueError("官方结算凭据与持仓不符")
            with db:
                db.execute("UPDATE direct_checks SET settlement=?, proceeds=? WHERE cut=? AND proceeds IS NULL",
                           (encode(official), row["qty"] * official["payout"] // SCALE, row["cut"]))
        except ERRORS:
            continue  # Keeps the position open until its exact token has an official payout.


def snapshot(db):
    used, pnl = balances(db)
    checks, fills, closed = db.execute("""SELECT count(*),count(CASE WHEN qty>0 THEN 1 END),
                                      count(proceeds) FROM direct_checks""").fetchone()
    last = db.execute("SELECT cut,reason,receipt FROM direct_checks ORDER BY cut DESC LIMIT 1").fetchone()
    if last:
        evidence = json.loads(last["receipt"] or "{}")
        last = {"cut": last["cut"], "reason": last["reason"]}
        first_asks = (evidence.get("first") or {}).get("asks")
        limit = evidence.get("max_cost_per_share")
        if first_asks and limit is not None and "含费买价" not in last["reason"]:
            last["reason"] += f"（初始卖一 {100*first_asks[0][0]/SCALE:g}¢，含费可买上限 {100*limit/SCALE:.3f}¢）"
    return {"checks": checks, "fills": fills, "closed": closed, "realized": pnl / SCALE,
            "available": (INITIAL + pnl - used) / SCALE, "open_cost": used / SCALE,
            "last": last,
            "entries": [dict(row) for row in db.execute("""SELECT cut,strike,qty,spent,fee,proceeds
                           FROM direct_checks WHERE qty>0 ORDER BY cut DESC LIMIT 30""")]}
