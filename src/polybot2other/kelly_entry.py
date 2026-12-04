"""Bounded pullback entries for prospective, validated Kelly Paper signals."""
from dataclasses import asdict
import json
import math

from .main_r1_execution import _fee_safe_ceiling
from .models import MarketRound
from .optimized_reference import SPOT, TWAP
from .paper_execution import buy_terms, floor_to, sweep_book
from .shared_market_inputs import MarketInputs, reference_error


LEGACY_POLICY = "kelly-pullback-60s-v1"
POLICY = "kelly-pullback-spot-confirmed-v2"
WINDOW = 60


def visible_budget(book, limit):
    return floor_to(sum(x["price"]*x["size"] for x in book["asks"] if x["price"] <= limit+1e-9), 2)


def plan_watch(opportunity, frame, info, settings, now):
    prediction = opportunity["probability"]
    if (not prediction.get("ready") or prediction.get("estimator") != "bucket"
            or not opportunity.get("paper_limit") or opportunity.get("paper_limit_error")):
        return None
    side = opportunity["side"]
    p = prediction["p_conservative"]
    first_limit = _fee_safe_ceiling(p, 0., opportunity["ceiling"], info)
    if first_limit is None or frame.quotes[side]["best_ask"] <= first_limit + 1e-9:
        return None
    end, at = frame.market.ends_at, opportunity["decision_at"]
    if not end-settings.max_time_left_seconds <= now < end-settings.min_time_left_seconds:
        return None
    # A pullback can change the distribution of wins. Require the configured
    # MAIN edge again and stop at the boundary of the validated time bucket.
    limit = _fee_safe_ceiling(p, settings.min_edge, first_limit, info)
    until = min(at+WINDOW, end-settings.min_time_left_seconds)
    if end-at > 120:
        until = min(until, end-120)
    if limit is None or until <= now:
        return None
    return {"origin": opportunity, "market": asdict(frame.market), "limit": limit, "until": until, "policy": POLICY}


def review_watch(watch, frame, info, settings, now):
    """Every condition uses the current quote or the immutable initial signal."""
    if now >= watch["until"]:
        return "EXPIRED", "等价窗口结束", None
    origin = watch["origin"]
    side = origin["side"]
    if (not frame.market or frame.error or frame.market.round_id != origin["round_id"]
            or any(getattr(frame.market, key) != watch["market"][key] for key in
                   ("condition_id", "target_price", "ends_at", "up_token", "down_token"))
            or not 0 <= now-frame.observed_at <= 3 or frame.observed_at <= origin["decision_at"]
            or reference_error(frame.market, frame.reference, now)
            or any(frame.quote_error(s, now) for s in ("Up", "Down"))):
        return "WAITING", "等待同一市场的新鲜盘口和参考价", None
    target = frame.market.target_price
    latest = frame.reference["latest"]
    sign = 1 if side == "Up" else -1
    distance = sign*(latest[SPOT]["price"]-target)/target*10000
    if distance <= -settings.min_price_distance_bps:
        return "REVERSED", "BTC 已向反方向越过信号门槛", None
    twap = latest.get(TWAP, {})
    if (not all(type(twap.get(k)) in (int, float) and math.isfinite(twap[k]) for k in ("price","source_ms"))
            or not 0 <= now*1000-twap["source_ms"] <= 4000 or sign*(twap["price"]-target) <= 0):
        return "WAITING", "等待同源 TWAP 支持初始方向", None
    book = frame.quotes[side]
    if (min(book["received_ms"], book["source_ms"]) <= origin["decision_at"]*1000
            or book["best_ask"]-book["best_bid"] > settings.max_spread+1e-9):
        return "WAITING", "等待新报价或更小价差", None
    p = origin["probability"]["p_conservative"]
    limit = _fee_safe_ceiling(p, settings.min_edge, watch["limit"], info)
    if limit is None or book["best_ask"] > limit+1e-9:
        return "WAITING", "卖价仍高于含费限价", None
    if str(book.get("tick_size")) != str(info["tick_size"]):
        return "WAITING", "等待盘口与市场价格精度同步", None
    depth_budget = visible_budget(book, limit)
    try:
        terms = buy_terms(min(5., origin["paper_limit"], depth_budget), limit, info, book)
    except ValueError:
        return "WAITING", "等待可核验的下单金额、份数和盘口深度", None
    quote = sweep_book(book, "BUY", terms["limit"], info, notional_budget=terms["notional_budget"])
    if not quote["full"] or quote["shares"] <= 0:
        return "WAITING", "限价内的卖盘深度不足", None
    cost = quote["cash"]/quote["shares"]
    if p-cost+1e-12 < settings.min_edge:
        return "WAITING", "含费优势不足", None
    # The calibrated bucket was sampled on the original side of the opening price.
    # Do not buy the first executable pullback once spot has crossed that price.
    policy = watch.get("policy", LEGACY_POLICY)
    if policy == POLICY and distance <= 0:
        return "REVERSED", "首个可买报价出现时 BTC 现价已回到基准或转向，取消本场", None
    updated = {**origin, "decision_at": frame.observed_at, "snapshot_id": frame.snapshot_id,
               "quote_cost": cost, "ceiling": limit, "entry_policy": policy,
               "origin_decision_at": origin["decision_at"], "origin_quote_cost": origin["quote_cost"],
               "origin_snapshot_id": origin["snapshot_id"], "original_signal": origin["signal"],
               "visible_budget": depth_budget,
               "signal": {**origin["signal"], "entry_price": book["best_ask"],
                          "move_bps": sign*distance if policy == POLICY else origin["signal"]["move_bps"],
                          "reason": "现价及 TWAP 同向，回调含费优势达标" if policy == POLICY
                                    else "原信号限时回调买入，TWAP 方向一致且含费优势达标"}}
    return "TRIGGERED", "限价内出现可买卖盘", updated


class EntryWatches:
    """A trigger is journaled with its exact book before handing it to any wallet."""

    def __init__(self, model):
        self.model = model
        with model.lock, model.conn:
            model.conn.execute("""CREATE TABLE IF NOT EXISTS kelly_entry_watches(
                round_id TEXT PRIMARY KEY, expires_at REAL NOT NULL, status TEXT NOT NULL,
                plan TEXT NOT NULL, trigger TEXT, changed_at REAL NOT NULL)""")
            model.conn.execute("CREATE INDEX IF NOT EXISTS kelly_watch_status ON kelly_entry_watches(status)")

    def begin(self, watch):
        original = watch["origin"]
        with self.model.lock, self.model.conn as db:
            db.execute("INSERT OR IGNORE INTO kelly_entry_watches VALUES(?,?,'WAITING',?,NULL,?)",
                (original["round_id"], watch["until"], json.dumps(watch, allow_nan=False), original["decision_at"]))

    def expire(self, now):
        with self.model.lock, self.model.conn as db:
            db.execute("UPDATE kelly_entry_watches SET status='EXPIRED',changed_at=? WHERE status='WAITING' AND expires_at<=?",
                       (now, now))

    def waiting(self, rid):
        with self.model.lock:
            row = self.model.conn.execute("SELECT plan FROM kelly_entry_watches WHERE status='WAITING' AND round_id=?", (rid,)).fetchone()
            return json.loads(row[0]) if row else None

    def finish(self, rid, status, now, *, frame=None, info=None, opportunity=None):
        packet = None if opportunity is None else json.dumps(
            [asdict(frame), info, opportunity], allow_nan=False)
        with self.model.lock, self.model.conn as db:
            db.execute("UPDATE kelly_entry_watches SET status=?,changed_at=?,trigger=? WHERE round_id=? AND status='WAITING'",
                       (status, now, packet, rid))

    def dispatch(self, submit):
        with self.model.lock:
            triggers = list(self.model.conn.execute("SELECT round_id,trigger FROM kelly_entry_watches WHERE status='TRIGGERED'"))
        for rid, packet in triggers:
            frame, info, opportunity = json.loads(packet)
            frame["market"] = MarketRound(**frame["market"])
            if submit(MarketInputs(**frame), info, opportunity):
                with self.model.lock, self.model.conn as db:
                    db.execute("UPDATE kelly_entry_watches SET status='EVALUATED' WHERE round_id=? AND status='TRIGGERED'", (rid,))

    def terminal_skips(self):
        with self.model.lock:
            return {r[0] for r in self.model.conn.execute(
                "SELECT round_id FROM kelly_entry_watches WHERE status IN ('EXPIRED','REVERSED')")}

    def snapshot(self):
        with self.model.lock:
            counts = dict(self.model.conn.execute("SELECT status,COUNT(*) FROM kelly_entry_watches GROUP BY status"))
            row = self.model.conn.execute("SELECT plan,status,changed_at FROM kelly_entry_watches ORDER BY changed_at DESC LIMIT 1").fetchone()
        latest = None
        if row:
            plan = json.loads(row[0])
            latest = {"round_id": plan["origin"]["round_id"], "side": plan["origin"]["side"],
                      "limit": plan["limit"], "until": plan["until"], "status": row[1], "at": row[2]}
        return {"policy": POLICY, "window_seconds": WINDOW, "watched": sum(counts.values()),
                "waiting": counts.get("WAITING", 0), "triggered": counts.get("TRIGGERED", 0)+counts.get("EVALUATED", 0),
                "expired": counts.get("EXPIRED", 0), "reversed": counts.get("REVERSED", 0), "latest": latest}
