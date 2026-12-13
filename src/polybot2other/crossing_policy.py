"""BTC 方向筛选候选。只使用模拟账本和公开行情，官方结算后统计首笔方向。"""
from dataclasses import replace
import json
import math

from .managed_live_book import market_book_key
from .models import Signal
from .optimized_plus import read_momentum30
from .optimized_reference import SPOT, TWAP
from .paper_execution import PaperExecution


class ReceivedHistory:
    """优化版波动率和最后一分钟均价只读本次快照生成时已接收的点。"""

    def __init__(self, references, observed_at):
        self.references = references
        self.cutoff_ms = observed_at * 1000

    def points(self, channel, start_ms, end_ms):
        with self.references.lock:
            return self.references.conn.execute("""SELECT source_ms,price FROM reference_ticks
                WHERE channel=? AND source_ms BETWEEN ? AND ? AND received_ms<=?
                ORDER BY source_ms""", (channel, start_ms, min(end_ms, self.cutoff_ms), self.cutoff_ms)).fetchall()


def current_reference_ready(frame):
    latest = frame.reference.get("latest", {})
    at_ms = frame.observed_at * 1000
    for channel in (SPOT, TWAP):
        tick = latest.get(channel) or {}
        price, source, received = (tick.get(key) for key in ("price", "source_ms", "received_ms"))
        if (not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (price, source, received))
                or price <= 0 or not 0 <= at_ms-source <= 4000 or not 0 <= at_ms-received <= 2500):
            return False
    return True


def direction_evidence(references, frame, side):
    """基点表示相对价格的万分之一，沿用复盘中的严格方向条件。"""
    latest = frame.reference["latest"]
    spot, twap = latest.get(SPOT, {}), latest.get(TWAP, {})
    evidence = {"round_id": frame.market.round_id, "side": side, "decision_at": frame.observed_at,
                "snapshot_id": frame.snapshot_id, "target_price": frame.market.target_price,
                "spot_price": spot["price"],
                "spot_source_ms": spot.get("source_ms"), "spot_received_ms": spot.get("received_ms"),
                "twap_source_ms": twap.get("source_ms"), "twap_received_ms": twap.get("received_ms"),
                "twap_price": twap["price"], "twap_distance_bps": (twap["price"]/frame.market.target_price-1)*10000,
                "allowed": False}
    motion = read_momentum30(references, decision_at=frame.observed_at, forecast_source_ms=spot["source_ms"])
    evidence.update(motion)
    if not motion["momentum_available"]:
        return {**evidence, "reason": motion["momentum_reason"]}
    sign = 1 if side == "Up" else -1
    if sign * motion["momentum_30_bps"] <= 0:
        return {**evidence, "reason": "近30秒现价变动与拟买方向未同向"}
    if sign * (twap["price"]-frame.market.target_price) >= 0:
        return {**evidence, "reason": "60秒均价未处于开盘线另一侧"}
    return {**evidence, "allowed": True, "reason": "近30秒现价已同向，60秒均价仍在开盘线另一侧"}


class CrossingPaperExecution(PaperExecution):
    ROLLING_SECONDS = 24 * 60 * 60

    def _create_schema(self):
        super()._create_schema()
        with self.store._lock, self.store.conn:
            self.store.conn.execute("""CREATE TABLE IF NOT EXISTS crossing_observations (
                round_id TEXT NOT NULL REFERENCES market_rounds(round_id), stage TEXT NOT NULL,
                side TEXT NOT NULL, observed_at REAL NOT NULL, evidence_json TEXT NOT NULL,
                PRIMARY KEY(round_id,stage))""")
        self._observed_key = None
        self._observed_stages = set()
        self._last_wait_event = {}

    def event(self, code, message):
        # 高频等候原因可在页面实时看，同类等候事件每分钟最多落盘一次。
        now = self.clock()
        if code in {"SIGNAL_WAIT", "DATA_WAIT", "EXECUTION_WAIT", "ENTRY_LIMIT"}:
            if now-self._last_wait_event.get(code, -math.inf) < 60:
                self.last_event = {"code": code, "message": message, "at": now}
                return
            self._last_wait_event[code] = now
        super().event(code, message)

    def _evaluate(self, rule, frame, info):
        # 原优化信号仍使用本候选的独立余额、风险和公开费率，第一次评估和提交前复核共用此入口。
        if not current_reference_ready(frame):
            self.signals.last_features = {}
            return Signal("BTC", "NO_TRADE", 0, 0, 0, "等待已收到的新鲜现价和60秒均价"), None
        signal, limit = self.signals.evaluate("MAIN_OPTIMIZED", rule, frame.market, frame.reference,
            frame.quotes, frame.observed_at, info, market_input=frame,
            forecast_references=ReceivedHistory(self.feed.references, frame.observed_at))
        if signal.side not in ("Up", "Down") or limit is None:
            return signal, limit
        evidence = direction_evidence(self.feed.references, frame, signal.side)
        evidence.update(confidence=signal.confidence, entry_price=signal.entry_price, limit=limit)
        self.signals.last_features["crossing_decision"] = evidence
        self._observe(frame.market, evidence)
        if not evidence["allowed"]:
            return Signal("BTC", "NO_TRADE", 0, 0, 0, evidence["reason"]), None
        return replace(signal, reason="方向筛选候选：" + evidence["reason"]), limit

    def _observe(self, market, evidence):
        key = market_book_key(market)
        stage = "passed" if evidence["allowed"] else "filtered"
        if key == self._observed_key and stage in self._observed_stages:
            return
        with self.store._lock:
            if self._observed_key != key:
                saved = self.store.get_round(market.round_id)
                if saved is not None and key != tuple(saved[k] for k in ("round_id","condition_id","up_token","down_token")):
                    raise ValueError("同一期市场身份已变化，等待新一期信号")
                if saved is None:
                    self.store.upsert_round(market)
                self._observed_key = key
                self._observed_stages = {r[0] for r in self.store.conn.execute(
                    "SELECT stage FROM crossing_observations WHERE round_id=?", (market.round_id,))}
            # 每个阶段每期最多写一次。重启或同一帧复核均不会改变原来的预测方向。
            missing = {"base", stage} - self._observed_stages
            if missing:
                encoded = json.dumps(evidence, ensure_ascii=False, allow_nan=False)
                with self.store.conn:
                    self.store.conn.executemany("INSERT OR IGNORE INTO crossing_observations VALUES(?,?,?,?,?)",
                        [(market.round_id, k, evidence["side"], evidence["decision_at"], encoded) for k in missing])
                self._observed_stages.update(missing)

    def checked_crossing_decision(self, market, signal):
        e = self.signals.last_features.get("crossing_decision") or {}
        if (not e.get("allowed") or e.get("round_id") != market.round_id or e.get("side") != signal.side
                or e.get("entry_price") != signal.entry_price or e.get("target_price") != market.target_price):
            raise ValueError("缺少本次方向筛选的提交复核证据")
        return dict(e)

    def _entry_block(self, market, side, rule):
        with self.store._lock:
            # 部分成交不足一分钱的未结持仓也占一个名额。
            if self.store.conn.execute("SELECT 1 FROM trades WHERE status='OPEN' LIMIT 1").fetchone():
                return "已有一笔未结模拟持仓"
        return super()._entry_block(market, side, rule)

    def _budget_snapshot(self, rule):
        """持有账本锁读取。仅空仓且没有挂单时，按结算时间预估下次可容纳整笔预算的时间。"""
        risk = self.risk.risk_usage(self.strategy_id)
        daily = self.store.daily_realized_pnl()
        exposure = risk["loss_exposure"]
        remaining, blocked = self._loss_budget(rule, daily, exposure)
        blocked = blocked and not risk["slots"]
        ready_at = None
        if blocked:
            # 同时结算的盈亏一起移出窗口，盈利先过期时，剩余额度还可能进一步减少。
            projected = daily
            for settled_at, net in self.store.conn.execute("""SELECT settled_at,sum(pnl) FROM trades
                    WHERE status='SETTLED' AND settled_at>=? GROUP BY settled_at ORDER BY settled_at""",
                    (self.clock() - self.ROLLING_SECONDS,)):
                projected -= net
                if not self._loss_budget(rule, projected, exposure)[1]:
                    # 窗口含左端点，展示第一个完整可用秒。
                    ready_at = math.floor(settled_at + self.ROLLING_SECONDS) + 1
                    break
        return dict(rolling_pnl=round(daily, 6), loss_remaining=round(remaining, 6) if remaining is not None else None,
                    budget_blocked=blocked, budget_ready_at=ready_at)

    def snapshot(self):
        data = super().snapshot()
        with self.store._lock:
            # 每个阶段独立按市场首笔方向计数。同一场允许先过滤，再在新行情下通过。
            results = {k: dict(markets=0, settled=0, correct=0, wrong=0, pending=0)
                       for k in ("base", "passed", "filtered", "filled")}
            for stage, n, settled, correct in self.store.conn.execute("""WITH signals AS (
                SELECT stage,round_id,side FROM crossing_observations
                UNION ALL SELECT 'filled',t.round_id,t.side FROM trades t JOIN
                    (SELECT min(id) AS id FROM trades GROUP BY round_id) first ON t.id=first.id
            ) SELECT stage,count(*),count(m.outcome),sum(CASE WHEN m.outcome=s.side THEN 1 ELSE 0 END)
              FROM signals s LEFT JOIN market_rounds m ON m.round_id=s.round_id
                AND m.settlement_source='polymarket_official' AND m.outcome IN ('Up','Down')
              GROUP BY stage"""):
                results[stage] = dict(markets=n, settled=settled, correct=correct,
                                      wrong=settled-correct, pending=n-settled)
            days, total, best = self.store.conn.execute("""SELECT count(*),sum(net),max(net) FROM (
                SELECT sum(pnl) AS net FROM trades WHERE status='SETTLED'
                AND settlement_source='polymarket_official' AND settled_at IS NOT NULL
                GROUP BY date(settled_at,'unixepoch','+8 hours'))""").fetchone()
            results.update(self._budget_snapshot(data["rules"]))
        base = results["base"]["markets"]
        results.update(coverage=results["filled"]["markets"]/base if base else None, settlement_days=days,
                       net_without_best_day=round(total-max(0,best),6) if days else None)
        data["crossing"] = results
        return data
