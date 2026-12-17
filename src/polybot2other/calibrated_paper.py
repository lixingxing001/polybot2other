"""独立 BTC 模拟候选。只读取公开报价、官方结果和本账户 SQLite。"""
from dataclasses import replace
import time

from .btc_calibration import CalibrationStudy, MIN_TRAIN, calibrated_probability
from .crossing_paper_bot import CrossingTradeStore
from .crossing_policy import ReceivedHistory, current_reference_ready
from .experiments import CALIBRATED_PAPER_ID, CALIBRATED_PAPER_NAME
from .models import Signal
from .optimized_main import ForecastPaperBot
from .paper_execution import PaperExecution, fee_amount


class CalibratedTradeStore(CrossingTradeStore):
    """沿用市场身份校验。空闲期间每分钟保留一个净值点，账本有变动时立即记录。"""

    def record_equity(self):
        with self._lock:
            now = time.monotonic()
            if (self.conn.total_changes == getattr(self, "_equity_changes", None)
                    and now - self._equity_time < 60):
                return
            super().record_equity()
            self._equity_changes = self.conn.total_changes
            self._equity_time = now


class CalibratedPaperBot(ForecastPaperBot):
    policy_version = "btc-calibrated-paper-v1"

    def __init__(self, settings, store):
        super().__init__(settings, store, strategy_label=CALIBRATED_PAPER_NAME)
        self.forecast_settlements.observation_table = "calibration_observations"
        self.last_signal = {"side": "NO_TRADE", "reason": "等待优化版首个可验证信号"}

    def _ready(self):
        # 缺少专属撮合器或公开行情时不允许走旧版直成交路径。
        engine = self.paper_execution
        return (isinstance(engine, CalibratedPaperExecution) and engine.strategy_id == CALIBRATED_PAPER_ID
                and engine.store is self.store and self._shared_inputs_required
                and callable(self._shared_market_provider) and callable(engine.market_book_reader))

    def start(self):
        if self._ready():
            super().start()
        else:
            self._signal("PAPER_WAIT", "等待校准候选的模拟撮合器和公开行情")

    def optimized_tick(self):
        if self._ready():
            super().optimized_tick()

    def _resolve(self, now):
        self.forecast_settlements.check(now, self._official_result)

    def _official_result(self, round_id):
        market = self.store.get_round(round_id)
        return self.polymarket.get_paper_position_resolution(market) if market else None


class CalibratedPaperExecution(PaperExecution):
    # 限制首次信号的有效期，提交前仍须用新行情重新通过原模型和校准门槛。
    SIGNAL_TTL_SECONDS = 5

    def _create_schema(self):
        super()._create_schema()
        self.study = CalibrationStudy(self.store)
        self._wait_events = {}

    def event(self, code, message):
        # 等待原因随每帧报价变化，前端保持实时，落盘每类每分钟最多一次。
        if code in {"SIGNAL_WAIT", "DATA_WAIT", "EXECUTION_WAIT", "ENTRY_LIMIT"}:
            now = self.clock()
            previous = self._wait_events.get(code)
            if previous is not None and 0 <= now-previous < 60:
                self.last_event = {"code": code, "message": message, "at": now}
                return
            self._wait_events[code] = now
        super().event(code, message)

    def _entry_block(self, market, side, rule):
        with self.store._lock:
            # 一个市场只尝试一次，重启、取消、部分成交都不补单或反手。
            if self.store.conn.execute("SELECT 1 FROM paper_orders WHERE round_id=? LIMIT 1",
                                       (market.round_id,)).fetchone():
                return "本局已尝试模拟下单，等待下一局"
            if self.store.conn.execute("SELECT 1 FROM trades WHERE status='OPEN' LIMIT 1").fetchone():
                return "已有一笔未结模拟持仓"
        return super()._entry_block(market, side, rule)

    def _evaluate(self, rule, frame, info):
        def wait(reason):
            return Signal("BTC", "NO_TRADE", 0, 0, 0, reason), None

        self.signals.last_features = {}
        market, at = frame.market, frame.observed_at
        if (not market or market.symbol != "BTC" or market.ends_at-market.started_at != 300
                or not market.started_at <= at < market.ends_at or not current_reference_ready(frame)):
            return wait("等待本期 BTC 同源现价和 60 秒均价")
        # 与优化版同方向、同费用和波动约束。只读取当时已经接收的行情点。
        signal, limit = self.signals.evaluate("MAIN_OPTIMIZED", rule, market, frame.reference,
            frame.quotes, at, info, market_input=frame,
            forecast_references=ReceivedHistory(self.feed.references, at))
        if signal.side not in ("Up", "Down") or limit is None:
            return signal, limit
        error = frame.quote_error(signal.side, at)
        if error:
            return wait(error)
        fee = fee_amount(1, limit, info["fee_rate"], info["fee_exponent"])
        row = self.study.first_signal(frame, signal, limit, fee)
        self.signals.last_features["calibration"] = row
        if row["training"] < MIN_TRAIN:
            return wait(f"校准训练 {row['training']}/{MIN_TRAIN} 场，等待更多官方结算")
        if row["probability"] is None:
            return wait("当前分数段暂无已结训练市场，继续采样")
        if (row["side"] != signal.side or row["target"] != market.target_price
                or not 0 <= at-row["observed_at"] <= self.SIGNAL_TTL_SECONDS
                or not 0 <= self.clock()-row["observed_at"] <= self.SIGNAL_TTL_SECONDS):
            return wait("本局首个信号已变化或过期，保留原预测")
        # 复核只允许缩小额度与置信度，不能将新行情更高的分数套到首个信号上。
        if min(9, int(signal.confidence * 10)) != row["band"]:
            return wait("提交前分数段已改变，等待下一局")
        probability = min(row["probability"], calibrated_probability(
            signal.confidence, row["training"], row["band_count"], row["band_wins"]))
        limit = min(limit, row["limit_price"])
        edge = probability - limit - fee_amount(1, limit, info["fee_rate"], info["fee_exponent"])
        if signal.entry_price > limit or probability < self.signals.settings.min_confidence:
            return wait("首报限价或校准概率不满足优化版入场要求")
        if edge < max(.02, self.signals.settings.min_edge):
            return wait(f"校准概率 {probability:.2%}，限价含费后优势不足")
        return replace(signal, confidence=round(probability, 6),
                       reason=f"校准候选 · 概率 {probability:.2%} · 每份含费优势 ${edge:.4f}"), limit

    def decide(self):
        frame = super().decide()
        # 复用本候选已经读取的帧，不在共用的订单确认线程上轮询或请求盘口。
        if frame and frame.market:
            self._record_mark(frame)
        return frame

    def _record_mark(self, frame):
        # 确认可能超过 10 秒，使用持久化的模拟撮合时间，避免漏掉第一档。
        with self.store._lock:
            for order in self.pending():
                if (order["phase"] == "CONFIRMING" and order["action"] == "BUY"
                        and order["round_id"] == frame.market.round_id):
                    fill = order["fill"]
                    self.study.mark(frame, order["matched_at"], order["side"],
                                    fill["price"], fill["cash"]/fill["shares"])
                    return
            # 确认后仍按买单原始成交价和含费成本统计，避免部分卖出改变口径。
            row = self.store.conn.execute("""SELECT t.opened_at, p.side, p.avg_fill_price,
                    p.cash_spent/p.filled_shares FROM paper_orders p JOIN trades t ON p.trade_id=t.id
                WHERE p.round_id=? AND p.order_type='FAK' AND p.filled_shares>0 LIMIT 1""",
                (frame.market.round_id,)).fetchone()
            if row:
                self.study.mark(frame, *row)

    def snapshot(self):
        data = super().snapshot()
        data["calibration"] = self.study.snapshot(self.clock())
        return data
