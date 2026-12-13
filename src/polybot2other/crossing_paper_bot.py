"""BTC 主账户方向筛选候选的独立模拟运行器。"""
from .crossing_policy import CrossingPaperExecution
from .experiments import CROSSING_PAPER_ID, CROSSING_PAPER_NAMES
from .forecast_settlement import ForecastSettlements
from .optimized_main import OptimizedMainBot, OptimizedTradeStore


class CrossingTradeStore(OptimizedTradeStore):
    def upsert_round(self, market):
        # 共享行情同步也会更新 market_rounds，首次已知身份必须保留给官方结算和历史复核。
        with self._lock:
            saved = self.get_round(market.round_id)
            if saved:
                for field in ("condition_id", "up_token", "down_token"):
                    previous, current = saved[field], getattr(market, field)
                    if previous and current and previous != current:
                        raise ValueError(f"市场身份已变化，保留原始模拟记录 {market.round_id} {field}")
            super().upsert_round(market)


class CrossingSettlements(ForecastSettlements):
    observation_table = "crossing_observations"


class CrossingPaperBot(OptimizedMainBot):
    policy_version = "btc-optimized-crossing-paper-v1"

    def __init__(self, settings, store, *, strategy_id=CROSSING_PAPER_ID):
        self.crossing_id = strategy_id
        self.strategy_label = CROSSING_PAPER_NAMES[strategy_id]
        super().__init__(settings, store)
        self.last_signal = {"side": "NO_TRADE", "reason": "等待候选方向信号和模拟盘口"}
        self.settlements = CrossingSettlements(store)

    def _ready(self):
        # 禁止以普通优化版撮合器代替专属候选；共享盘口缺失时也不能退回旧决策路径。
        return (isinstance(self.paper_execution, CrossingPaperExecution)
                and self.paper_execution.strategy_id == self.crossing_id
                and self.paper_execution.store is self.store
                and self._shared_market_provider is not None and self._shared_inputs_required)

    def start(self):
        if not self._ready():
            self._signal("PAPER_WAIT", "等待候选专属模拟撮合器和共享盘口")
            return
        super().start()

    def optimized_tick(self):
        if self._ready():
            super().optimized_tick()

    def _resolve(self, now):
        self.settlements.check(now, self._official_result)

    def _official_result(self, round_id):
        # V2 有时只提供胜方，须用观察或开仓时持久化的条件和份额 ID 校验同一市场。
        market = self.store.get_round(round_id)
        if market is None:
            return None
        return self.polymarket.get_paper_position_resolution(market)

    def stop(self):
        super().stop()
        self.settlements.join()

    def diagnostics(self):
        return {**super().diagnostics(), "settlement_error": self.settlements.last_error}
