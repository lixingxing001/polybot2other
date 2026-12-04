"""Independent Paper wallets for a frozen common opportunity and fractional Kelly.

The R1 implementation is imported, never edited or monkeypatched. Its account,
arrival, confirmation and official-settlement contracts remain in effect inside
new, identity-bound Kelly databases. There is no live execution path here.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
from decimal import Decimal, ROUND_FLOOR
import json
import math
import threading
import time
from types import SimpleNamespace

from .main_r1_execution import MainR1Execution, _digest, _fee_safe_ceiling
from .models import Signal
from .paper_execution import PaperExecution, buy_terms, checked_info, sweep_book, floor_to
from .managed_live_client import maximum_fee_ratio
from .shared_market_inputs import reference_error, quote_error
from .split_settings import parse_paper_limit


KEY_FIXED = "KELLY_FIXED_PAPER_V1"
KEY_010 = "KELLY_010_PAPER_V1"
KEY_025 = "KELLY_025_PAPER_V1"
KEYS = {KEY_FIXED: None, KEY_010: .1, KEY_025: .25}
LABEL = "凯利稳健版"
LABELS = {KEY_FIXED: "固定小仓位对照", KEY_010: "凯利稳健版 · 0.1 凯利", KEY_025: "凯利稳健版 · 0.25 凯利"}


class _PolicySkip(ValueError):
    """Verified policy abstention; never use for absent execution evidence."""


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _floor_cash(value):
    return float(Decimal(str(value)).quantize(Decimal(".000001"), rounding=ROUND_FLOOR))


def size_order(book, info, ceiling, p, nav, budget_cap, fraction, *, paper_limit=None):
    """Requote a nonincreasing budget until rounded, fee-inclusive Kelly fits.

    ``None`` is the fixed-budget control; all modes still require positive
    conservative probability edge. Minimum exchange size is never rounded up.
    Returning a rejected result is deliberately distinct from a zero-cost fill.
    """
    result = {"allowed": False, "reason": "仓位参数无效", "amount": 0., "terms": None,
              "quote": None, "effective_cost": None, "full_kelly": None,
              "used_fraction": 0., "target_budget": 0., "kelly_fraction": fraction,
              "skip_class": "unavailable"}
    if (not all(_finite(v) for v in (ceiling, p, nav, budget_cap))
            or not 0 < ceiling < 1 or not 0 <= p <= 1 or nav <= 0 or budget_cap < 0
            or (fraction is not None and (not _finite(fraction) or not 0 < fraction <= 1))):
        return result
    # Old frozen opportunities carry the original $5 / 0.5% allocation.
    # Current opportunities already have a verified portfolio-risk budget.
    per_trade = min(5., .005 * nav) if paper_limit is None else float(parse_paper_limit(paper_limit))
    cap = _floor_cash(min(per_trade, budget_cap))
    if cap <= 0:
        return {**result, "reason": "没有剩余风险预算", "skip_class": "policy"}
    try:
        info = checked_info(info)
        if not isinstance(book, dict):
            raise ValueError("盘口无效")
        levels = book.get("asks")
        if not isinstance(levels, (list, tuple)) or not levels:
            raise ValueError("缺少可成交卖盘")
        for level in levels:
            if (not isinstance(level, dict) or not _finite(level.get("price"))
                    or not _finite(level.get("size")) or not 0 < level["price"] < 1
                    or level["size"] <= 0):
                raise ValueError("盘口档位无效")
        if not _finite(book.get("min_order_size")) or book["min_order_size"] <= 0:
            raise ValueError("缺少官方最小下单量")
        if str(book.get("tick_size")) != str(info["tick_size"]):
            raise ValueError("市场价格精度正在更新，等待同步")
        if not _finite(book.get("best_ask")) or not 0 < book["best_ask"] < 1:
            raise ValueError("最优卖盘无效")
        tick = float(info["tick_size"])
        limit = round(math.floor(min(ceiling, 1-tick)/tick+1e-9)*tick, 6)
        if limit <= 0 or book["best_ask"] > limit+1e-8:
            raise _PolicySkip("限价内无可买入价格")
        fee_ratio = maximum_fee_ratio(info["fee_rate"], info["fee_exponent"], tick, limit)
        amount = cap
        # Always move downward. Budget precision may change per-share rounded
        # fees, so every final amount receives a fresh full-depth quote.
        for _ in range(64):
            reserve_notional = amount/(1+fee_ratio)
            if (reserve_notional/limit+1e-8 < book["min_order_size"]
                    or floor_to(reserve_notional, 2) < 1):
                raise _PolicySkip("凯利预算低于官方最小下单金额或份数")
            terms = buy_terms(amount, ceiling, info, book)
            quote = sweep_book(book, "BUY", terms["limit"], info,
                               notional_budget=terms["notional_budget"])
            if (not quote["full"] or quote["shares"] <= 0
                    or quote["shares"] + 1e-8 < terms["minimum_shares"]):
                raise ValueError("预算不足最小份数或完整成交深度")
            cost = quote["cash"] / quote["shares"]
            if not _finite(cost) or not 0 < cost < 1 or quote["cash"] > amount + 1e-8:
                raise ValueError("含费成本或可兑付份额无效")
            full = max(0., (p-cost)/(1-cost))
            # A limit order may arrive after cheaper levels disappear. Size
            # conservatively against its used worst price as well as the VWAP,
            # with a tiny fee-rounding margin, before deriving the legal limit.
            sizing_cost = cost
            if fraction is not None:
                rate, exponent = float(info["fee_rate"]), float(info["fee_exponent"])
                worst_price = max(level["price"] for level in quote["levels"])
                worst_cost = worst_price + rate*(worst_price*(1-worst_price))**exponent
                sizing_cost = max(cost, worst_cost + (1e-6 if rate else 0.))
            sizing_full = max(0., (p-sizing_cost)/(1-sizing_cost)) if sizing_cost < 1 else 0.
            target = cap if fraction is None else min(cap, fraction * sizing_full * nav)
            result.update(terms=terms, quote=quote, effective_cost=cost, full_kelly=full,
                          sizing_effective_cost=sizing_cost, target_budget=target)
            if p <= cost:
                return {**result, "reason": "保守概率不足以覆盖实际含费成本", "skip_class": "policy"}
            if amount <= target + 1e-10:
                if fraction is not None:
                    implied_full_fraction = amount/(fraction*nav)
                    if not 0 < implied_full_fraction < 1:
                        raise _PolicySkip("凯利仓位无法映射到合法成交成本上限")
                    cost_ceiling = (p-implied_full_fraction)/(1-implied_full_fraction)
                    guarded_limit = _fee_safe_ceiling(cost_ceiling, 0., terms["limit"], info)
                    if guarded_limit is None:
                        raise _PolicySkip("凯利成本上限内没有合法价格档位")
                    guarded_terms = buy_terms(amount, guarded_limit, info, book)
                    guarded_quote = sweep_book(book, "BUY", guarded_terms["limit"], info,
                        notional_budget=guarded_terms["notional_budget"])
                    if (not guarded_quote["full"] or guarded_quote["shares"] <= 0
                            or guarded_quote["shares"]+1e-8 < guarded_terms["minimum_shares"]):
                        raise _PolicySkip("凯利成本上限内不足完整成交深度或最小份数")
                    guarded_cost = guarded_quote["cash"]/guarded_quote["shares"]
                    guarded_full = max(0., (p-guarded_cost)/(1-guarded_cost)) if 0 < guarded_cost < 1 else 0.
                    if (not _finite(guarded_cost) or guarded_quote["cash"] > amount+1e-8
                            or p <= guarded_cost or amount > fraction*guarded_full*nav+1e-10):
                        raise ValueError("最终含费报价未满足冻结凯利仓位约束")
                    result.update(terms=guarded_terms, quote=guarded_quote,
                        effective_cost=guarded_cost, full_kelly=guarded_full,
                        effective_cost_ceiling=cost_ceiling)
                return {**result, "allowed": True, "reason": "含费报价与仓位上限检查通过",
                        "amount": amount, "used_fraction": amount/nav}
            reduced = _floor_cash(target)
            if reduced <= 0 or reduced >= amount:
                return {**result, "reason": "凯利预算不足可执行精度", "skip_class": "policy"}
            amount = reduced
        return {**result, "reason": "仓位与成交成本尚未收敛，本次跳过"}
    except _PolicySkip as exc:
        return {**result, "reason": str(exc)[:240], "skip_class": "policy"}
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        return {**result, "reason": str(exc)[:240]}


class KellyExecution(MainR1Execution):
    """One isolated wallet; only the runner's frozen opportunities may enter."""

    def __init__(self, bot, strategy_id, base_settings, *, frame_reader, info_reader,
                 book_reader, config_reader, feed, policy=None, clock=time.time,
                 fraction=None):
        if strategy_id not in KEYS:
            raise ValueError("凯利执行器只接受独立凯利账本 ID")
        expected = KEYS[strategy_id]
        if fraction is not None and fraction != expected:
            raise ValueError("凯利比例与账本身份不一致")
        if base_settings.live_trading_runtime_enabled or base_settings.managed_live_enabled:
            raise ValueError("Kelly is PAPER_ONLY; live execution must be disabled")
        self.fraction = expected
        self.base_settings = base_settings
        self._decision_lock = threading.RLock()
        self.entry_plan_reader = None
        self.last_risk = {"allowed": False, "budget": 0., "nav": None, "reason": "等待账户估值"}
        self.last_observation_valid = False
        self._last_poll_risk_at = self._last_poll_account = None
        self.frozen_config = deepcopy(config_reader())
        if (self.frozen_config.get("live_enabled") is not False
                or self.frozen_config.get("mode") != "PAPER_ONLY"):
            raise ValueError("凯利配置必须明确 PAPER_ONLY 且 live_enabled=false")
        self.config_hash = _digest(self.frozen_config)
        self._assert_private_store(bot.store, strategy_id)
        PaperExecution.__init__(self, bot, strategy_id, base_settings,
            frame_reader=frame_reader, info_reader=info_reader, book_reader=book_reader,
            config_reader=config_reader, feed=feed, policy=policy, clock=clock)

    def _order_budget_limit(self, terms):
        # Both copies are captured in the reservation. A settings change must
        # never reprice an in-flight order or its restart reconciliation.
        decision = terms["r1_decision"]
        configured = decision["opportunity"].get("paper_limit")
        if configured is None:
            return super()._order_budget_limit(terms)
        limit = float(parse_paper_limit(configured))
        if decision["risk"].get("paper_limit") != limit or terms["amount"] > decision["risk"]["budget"]:
            raise ValueError("订单未通过冻结的模拟资金上限核对")
        return limit

    def _create_schema(self):
        super()._create_schema()
        with self.store._lock, self.store.conn:
            self.store.conn.execute("""CREATE TABLE IF NOT EXISTS kelly_opportunities(
                opportunity_id TEXT PRIMARY KEY, round_id TEXT NOT NULL, observed_at REAL NOT NULL,
                status TEXT NOT NULL, order_id INTEGER, detail_json TEXT NOT NULL)""")

    def _init_signals(self, base_settings, feed):
        # No strategy reevaluation and no LiveSignals client is needed here.
        self.signals = SimpleNamespace(last_features={})

    def decide(self):
        raise ValueError("凯利执行器只接受共同机会，不单独重选信号")

    def enqueue_buy(self, *args, **kwargs):
        raise ValueError("必须通过 submit_opportunity 提交冻结的共同机会")

    def _save_attempt(self, ident, status, detail, order_id=None):
        encoded = json.dumps(detail, ensure_ascii=False, sort_keys=True, allow_nan=False)
        with self.store._lock, self.store.conn:
            self.store.conn.execute("UPDATE kelly_opportunities SET status=?,order_id=?,detail_json=? WHERE opportunity_id=?",
                                    (status, order_id, encoded, ident))

    def submit_opportunity(self, frame, info, opportunity):
        """Attempt an immutable common opportunity once, including skips.

        The committed attempt prevents a restarted account from chasing a later
        book for an opportunity that the other comparison arms already consumed.
        """
        with self._decision_lock, self.lock:
            if not isinstance(opportunity, dict):
                raise ValueError("共同机会必须是冻结的字段对象")
            opportunity = deepcopy(opportunity)
            ident = opportunity.get("opportunity_id") or opportunity.get("snapshot_id")
            if not isinstance(ident, str) or not 1 <= len(ident) <= 200:
                raise ValueError("共同机会缺少有效标识")
            round_id = opportunity.get("round_id")
            if not isinstance(round_id, str) or not round_id:
                raise ValueError("共同机会缺少市场标识")
            # Validate serializability before recording a one-time attempt.
            encoded = json.dumps(opportunity, ensure_ascii=False, sort_keys=True, allow_nan=False)
            with self.store._lock, self.store.conn:
                inserted = self.store.conn.execute("INSERT OR IGNORE INTO kelly_opportunities VALUES(?,?,?,'EVALUATING',NULL,?)",
                    (ident, round_id, self.clock(), encoded)).rowcount
            if not inserted:
                return None
            details = {"opportunity": opportunity, "fraction": self.fraction}
            order_id = None
            try:
                config = self._config()
                info = checked_info(info)
                now = self.clock()
                if (not frame.market or frame.error or frame.market.round_id != round_id
                        or opportunity.get("snapshot_id") != frame.snapshot_id
                        or not _finite(opportunity.get("decision_at"))
                        or opportunity["decision_at"] != frame.observed_at
                        or not 0 <= now-frame.observed_at <= min(3., self.base_settings.max_quote_age_ms/1000)):
                    raise ValueError("共同机会与最终行情帧或时钟不一致")
                reference_issue = reference_error(frame.market, frame.reference, now)
                if reference_issue:
                    raise ValueError(reference_issue)
                if not frame.market.ends_at-self.base_settings.max_time_left_seconds <= now < frame.market.ends_at-self.base_settings.min_time_left_seconds:
                    raise ValueError("共同机会已离开入场时间窗口")
                signal = Signal(**opportunity["signal"])
                if (signal.symbol != "BTC" or signal.side not in ("Up", "Down")
                        or opportunity.get("side") != signal.side
                        or not _finite(opportunity.get("raw_score"))
                        or signal.confidence != opportunity["raw_score"]
                        or not 0 <= signal.confidence <= 1
                        or not _finite(signal.entry_price) or not 0 < signal.entry_price < 1
                        or not _finite(signal.move_bps)):
                    raise ValueError("共同机会的方向或原始信号不一致")
                probability = opportunity.get("probability", {})
                p = probability.get("p_conservative")
                estimate = probability.get("p_estimate", probability.get("p_est"))
                if probability.get("ready") is False:
                    raise _PolicySkip("等待可验证的保守概率，不使用原始分数替代")
                if (probability.get("ready") is not True or not _finite(p) or not _finite(estimate)
                        or not 0 <= p <= estimate <= 1):
                    raise ValueError("等待可验证的保守概率，不使用原始分数替代")
                ceiling = opportunity.get("ceiling")
                if not _finite(ceiling) or not 0 < ceiling < 1:
                    raise ValueError("共同机会的限价无效")
                frame = self._frame(frame, info)
                error = quote_error(frame.market, frame.quotes, signal.side, now)
                if error:
                    raise ValueError(error)
                self.info_cache[round_id] = info
                risk = self.risk_checkpoint(frame)
                if opportunity.get("paper_limit_error"):
                    raise ValueError("模拟单笔额度读取失败，本次机会跳过")
                paper_limit = opportunity.get("paper_limit")
                if paper_limit is not None and risk["allowed"]:
                    limit = float(parse_paper_limit(paper_limit))
                    # Retain the shared guard's trading halts and portfolio exposure
                    # cap. Replace only the historical per-entry sizing policy.
                    available = min(limit, risk["available_cash"], risk["remaining_risk_budget"])
                    risk = {**risk, "frozen_template_budget": risk["budget"], "paper_limit": limit,
                            "budget": _floor_cash(available)}
                if opportunity.get("entry_policy") and risk["allowed"]:
                    from .kelly_entry import POLICY, visible_budget
                    if opportunity["entry_policy"] != POLICY:
                        raise ValueError("回调入场规则版本无效")
                    depth_budget = visible_budget(frame.quotes[signal.side], ceiling)
                    risk = {**risk, "visible_budget": depth_budget, "budget": min(risk["budget"], depth_budget)}
                details["risk"] = risk
                if self.bot.paper_trading_paused:
                    raise _PolicySkip("已暂停新增风险，已有订单继续处理")
                if getattr(self.bot, "_stop", None) and self.bot._stop.is_set():
                    raise ValueError("服务正在停止，本次机会处理不可用")
                if not config["strategies"][self.strategy_id].get("enabled", True):
                    raise _PolicySkip("本研究账户已停止新增风险")
                if not risk["allowed"]:
                    known_limit = risk.get("reason") in {
                        "daily_loss_limit", "unresolved_round_limit", "no_available_cash",
                        "exposure_limit", "budget_below_precision"}
                    peak_halt = (risk.get("reason") == "persistent_halt"
                        and bool(risk.get("persistent_halts"))
                        and set(risk["persistent_halts"]) == {"peak_drawdown_limit"})
                    if risk.get("valuation_status") == "verified" and (known_limit or peak_halt):
                        raise _PolicySkip(risk["reason"])
                    raise ValueError(risk["reason"])
                block = self._entry_block(frame.market, signal.side)
                if block:
                    with self.store._lock:
                        consumed = self.store.conn.execute("SELECT 1 FROM trades WHERE round_id=?", (round_id,)).fetchone()
                    if consumed:
                        raise _PolicySkip(block)
                    raise ValueError(block)
                safe_ceiling = _fee_safe_ceiling(p, 0., ceiling, info)
                if safe_ceiling is None:
                    raise _PolicySkip("保守概率不足以覆盖合法价格档位成本")
                sizing = size_order(frame.quotes[signal.side], info, safe_ceiling, p,
                                    risk["nav"], risk["budget"], self.fraction, paper_limit=paper_limit)
                details["sizing"] = sizing
                if not sizing["allowed"]:
                    if sizing.get("skip_class") == "policy":
                        raise _PolicySkip(sizing["reason"])
                    raise ValueError(sizing["reason"])
                self.rules = {**config["strategies"][self.strategy_id], "stake_dollars": sizing["amount"]}
                self.signals.last_features = {"probability": probability, "kelly": sizing,
                    "opportunity_id": ident, "raw_score": signal.confidence}
                self._record_signal(signal)
                plan = {"candidate_key": "MAIN", "signal_family": "MAIN", "price_floor": None,
                        "selection_id": ident, "regime": opportunity.get("regime", "kelly_common"),
                        "reason": "共同机会已冻结；只比较资金管理方式"}
                terms = dict(sizing["terms"])
                details.update(signal=asdict(signal), plan=plan, quote=sizing["quote"],
                    net_edge={"score": p, "min_edge": 0., "quote_all_in_price": sizing["effective_cost"]})
                terms.update(r1_plan=plan, r1_quote=sizing["quote"], r1_frame=frame.snapshot_id,
                    r1_observed_at=frame.observed_at, r1_config_hash=self.config_hash,
                    r1_decision=deepcopy(details), kelly_opportunity_id=ident)
                self._config()
                order_id = self._queue(frame.market, signal, "BUY", terms, config["revision"],
                                      max(self.policy.arrival_floor_seconds, self.clock()-frame.observed_at))
                self._save_attempt(ident, "SUBMITTED", details, order_id)
                self._audit(frame, "KELLY_SUBMITTED", order_id=order_id, **details)
                self.event("IN_FLIGHT", "凯利共同机会已模拟提交，等待到达盘口")
                return order_id
            except (ValueError, TypeError, KeyError, OverflowError) as exc:
                details["reason"] = str(exc)[:240]
                if order_id is not None:
                    # An already reserved order is never mislabeled a skip if
                    # subsequent diagnostic persistence fails.
                    self._save_attempt(ident, "SUBMITTED", details, order_id)
                    raise
                details["skip_class"] = "policy" if isinstance(exc, _PolicySkip) else "unavailable"
                self._save_attempt(ident, "SKIPPED", details)
                self.event("KELLY_WAIT", details["reason"])
                self._audit(None, "KELLY_SKIPPED", round_id=round_id, **details)
                return None

    def recover(self):
        super().recover()
        # A crash after the atomic reserve but before the diagnostic update is
        # resolved from the durable order, never by submitting the opportunity again.
        with self.store._lock:
            rows = self.store.conn.execute("SELECT order_id,payload FROM paper_sim_orders").fetchall()
        for row in rows:
            payload = json.loads(row["payload"])
            ident = payload.get("kelly_opportunity_id")
            if not ident:
                continue
            with self.store._lock:
                attempt = self.store.conn.execute("SELECT status FROM kelly_opportunities WHERE opportunity_id=?", (ident,)).fetchone()
            if attempt and attempt["status"] == "EVALUATING":
                self._save_attempt(ident, "SUBMITTED", payload["r1_decision"], row["order_id"])

    def _arrive(self, order):
        # Request a new public receipt inside the original matching window.
        # Older campaigns and orders retain their recorded arrival behavior.
        from .kelly_entry import POLICY
        opportunity = order.get("r1_decision", {}).get("opportunity", {})
        request = getattr(self.feed, "request_arrival_book", None)
        arrival = order["submitted_at"] + order["arrival_delay"]
        deadline = arrival + self.policy.max_poll_lateness_seconds
        now = self.clock()
        if request and opportunity.get("entry_monitor_policy") == POLICY and arrival <= now < deadline:
            frame = self.frame_reader()
            if frame.market and frame.market.round_id == order["round_id"] and now < frame.market.ends_at:
                side = order["side"]
                if frame.quote_error(side, now) or frame.quotes[side]["received_ms"] < arrival*1000:
                    request(frame.market, side, deadline)
                    return
        return super()._arrive(order)

    def _observe_buy_arrival(self, order, now, book, consumed, fill):
        super()._observe_buy_arrival(order, now, book, consumed, fill)
        ident = order.get("kelly_opportunity_id")
        if not ident:
            return
        with self.store._lock:
            row = self.store.conn.execute("SELECT status,detail_json FROM kelly_opportunities WHERE opportunity_id=?", (ident,)).fetchone()
        if row:
            details = json.loads(row["detail_json"])
            details["actual_arrival"] = {"at": now, "cash": fill["cash"], "shares": fill["shares"],
                "fee": fill["fee"], "effective_cost": fill["cash"]/fill["shares"] if fill["shares"] > 0 else None,
                "source_ms": book.get("source_ms"), "received_ms": book.get("received_ms")}
            details["actual_arrival"].update(self._actual_fraction_check(order, fill))
            self._save_attempt(ident, row["status"], details, order["order_id"])

    def _actual_fraction_check(self, order, fill):
        """Audit real matched cash and net redeemable shares; never erase fills."""
        if fill.get("shares", 0) <= 0:
            return {"fraction_check": "not_applicable"}
        decision = order.get("r1_decision", {})
        p = decision.get("net_edge", {}).get("score")
        nav = decision.get("risk", {}).get("nav")
        cost = fill["cash"]/fill["shares"]
        if self.fraction is None:
            edge_drift = not (_finite(p) and _finite(cost) and p > cost)
            result = {"fraction_check": "not_applicable", "actual_fraction_drift": None,
                      "actual_edge_drift": edge_drift}
            if edge_drift and _finite(p) and _finite(nav) and nav > 0:
                proof = self._rounding_evidence(order, fill, p, nav)
                if proof is not None:
                    result.update(fraction_check="rounding_only", quantization=proof)
            return result
        valid = (_finite(p) and _finite(nav) and nav > 0 and _finite(cost)
                 and 0 < cost < 1 and _finite(fill["cash"]) and fill["cash"] > 0)
        full = max(0., (p-cost)/(1-cost)) if valid else 0.
        allowed_cash = self.fraction*full*nav if valid else 0.
        matched_fraction = fill["cash"]/nav if valid else None
        passed = bool(valid and p > cost and fill["cash"] <= allowed_cash+1e-10)
        result = {"fraction_check": "passed" if passed else "kelly_fraction_drift",
                "actual_full_kelly": full if valid else None,
                "actual_used_fraction": matched_fraction,
                "actual_allowed_cash": allowed_cash if valid else None,
                "actual_fraction_drift": not passed}
        if not passed and _finite(p) and _finite(nav) and nav > 0:
            proof = self._rounding_evidence(order, fill, p, nav)
            if proof is not None:
                result.update(fraction_check="rounding_only", quantization=proof)
        return result

    def _rounding_evidence(self, order, fill, p, nav):
        """Prove recorded cash differs only by the documented per-level rounding.

        Positive fills and their actual costs stay untouched. This is not a
        relaxed monetary tolerance: every recorded level must reproduce exactly,
        and the unrounded transaction must obey the original Kelly constraint.
        """
        try:
            info = checked_info(order["info"])
            rate, exponent = float(info["fee_rate"]), float(info["fee_exponent"])
            levels = fill["levels"]
            if not isinstance(levels, list) or not levels:
                return None
            raw_cash = raw_shares = 0.
            gross = fee = 0.
            evidence = []
            for level in levels:
                price, shares = level["price"], level["shares"]
                if (not _finite(price) or not _finite(shares) or not 0 < price < 1
                        or shares <= 0 or shares != round(shares, 6)
                        or price > order["limit"]+1e-8):
                    return None
                raw_notional = shares*price
                raw_fee = shares*rate*(price*(1-price))**exponent
                rounded_notional, rounded_fee = round(raw_notional, 6), round(raw_fee, 6)
                rounded_cash = round(rounded_notional+rounded_fee, 6)
                if (level.get("notional") != rounded_notional or level.get("fee") != rounded_fee
                        or level.get("cash_spent") != rounded_cash
                        or abs(rounded_notional-raw_notional) > .5e-6+1e-12
                        or abs(rounded_fee-raw_fee) > .5e-6+1e-12):
                    return None
                raw_cash += raw_notional+raw_fee
                raw_shares += shares
                gross += rounded_notional
                fee += rounded_fee
                evidence.append({"price": price, "shares": shares,
                    "unrounded_notional": raw_notional, "unrounded_fee": raw_fee,
                    "rounded_notional": rounded_notional, "rounded_fee": rounded_fee})
            total_gross, total_fee = round(gross, 6), round(fee, 6)
            if (fill.get("shares") != round(raw_shares, 6)
                    or fill.get("notional") != total_gross or fill.get("fee") != total_fee
                    or fill.get("cash") != round(total_gross+total_fee, 6)
                    or raw_shares <= 0 or raw_cash <= 0):
                return None
            bound = len(levels)*1e-6  # 0.5e-6 notional + 0.5e-6 fee per level.
            delta = fill["cash"]-raw_cash
            raw_cost = raw_cash/raw_shares
            if not 0 < raw_cost < p <= 1 or abs(delta) > bound+1e-12:
                return None
            raw_allowed = None
            if self.fraction is not None:
                raw_full = (p-raw_cost)/(1-raw_cost)
                raw_allowed = self.fraction*raw_full*nav
                if raw_cash > raw_allowed+1e-10:
                    return None
            return {"rule": "six_decimal_notional_and_fee_per_level",
                    "levels": evidence, "unrounded_cash": raw_cash,
                    "unrounded_effective_cost": raw_cost, "unrounded_allowed_cash": raw_allowed,
                    "cash_rounding_delta": delta, "cash_rounding_bound": bound}
        except (ValueError, TypeError, KeyError, OverflowError, ZeroDivisionError):
            return None

    def _consume(self, order, fill):
        if fill.get("shares", 0) <= 0:
            return
        check = self._actual_fraction_check(order, fill)
        # Preserve R1's positive-fill round consumption and all unrelated
        # guards. Only a proven rounding-only discrepancy receives this local
        # exception; no old halt is removed and no persisted evidence changes.
        with self.store._lock, self.store.conn:
            self.store.conn.execute("INSERT INTO main_r1_round_locks VALUES(?,'CONSUMED',?,?,?) ON CONFLICT(round_id) DO UPDATE SET state='CONSUMED',order_id=excluded.order_id,updated_at=excluded.updated_at,reason=excluded.reason",
                (order["round_id"], order["order_id"], self.clock(), "任意正成交永久消耗整轮"))
        floor = order.get("r1_plan", {}).get("price_floor")
        if floor is not None and fill["cash"] < round(floor*fill["shares"], 6):
            self.guard.halt("floor_drift", now=self.clock())
        net_edge = order.get("r1_decision", {}).get("net_edge")
        if net_edge is not None and check["fraction_check"] != "rounding_only":
            if net_edge["score"]-fill["cash"]/fill["shares"]+1e-12 < net_edge["min_edge"]:
                self.guard.halt("net_edge_drift", now=self.clock())
        if check["fraction_check"] == "kelly_fraction_drift":
            self.guard.halt("kelly_fraction_drift", now=self.clock())
        if check["fraction_check"] == "rounding_only":
            self._audit(None, "KELLY_ROUNDING_ONLY", order_id=order["order_id"],
                        round_id=order["round_id"], fill=fill, fraction_check=check)
            self.event("KELLY_ROUNDING_ONLY", "极小部分成交出现可核验的金额舍入偏差；实际费用与份额已保留")

    def snapshot(self):
        result = super().snapshot()
        with self.store._lock:
            counts = dict(self.store.conn.execute("SELECT status,count(*) FROM kelly_opportunities GROUP BY status"))
            row = self.store.conn.execute("SELECT * FROM kelly_opportunities ORDER BY observed_at DESC,rowid DESC LIMIT 1").fetchone()
            latest = {**dict(row), "detail": json.loads(row["detail_json"])} if row else None
            if latest:
                latest.pop("detail_json")
        result.update(name=LABELS[self.strategy_id], strategy_id=self.strategy_id,
                      kelly={"fraction": self.fraction, "attempts": counts, "last_attempt": latest})
        return result
