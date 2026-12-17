from __future__ import annotations

from dataclasses import dataclass, replace

from .execution import ORDER_TYPE_FAK


STRATEGY_FAMILY_SINGLE = "SINGLE"
STRATEGY_FAMILY_PAIR = "PAIR"
STRATEGY_FAMILY_REALTIME_MAKER = "REALTIME_MAKER"
STRATEGY_FAMILY_LLM_SUPER_AGENT = "LLM_SUPER_AGENT"
SINGLE_ENTRY_MODE_LEGACY = "LEGACY"
SINGLE_ENTRY_MODE_STRICT = "STRICT"
SINGLE_ENTRY_MODE_REVERSAL = "REVERSAL"
SINGLE_ENTRY_MODE_STOP_AND_FLIP = "STOP_AND_FLIP"
SIGNAL_SIDE_MODE_BASE = "BASE"
SIGNAL_SIDE_MODE_REVERSE = "REVERSE"
SIGNAL_FILTER_MODE_NONE = "NONE"
SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE = "AGGRESSIVE_EDGE"
SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V1 = "AGGRESSIVE_EDGE_V1"
SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V2 = "AGGRESSIVE_EDGE_V2"
SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V3 = "AGGRESSIVE_EDGE_V3"
SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_DIAGNOSTIC = "AGGRESSIVE_EDGE_DIAGNOSTIC"
SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V4_DIAGNOSTIC = "AGGRESSIVE_EDGE_V4_DIAGNOSTIC"
SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V5_DIAGNOSTIC = "AGGRESSIVE_EDGE_V5_DIAGNOSTIC"
SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V6_DIAGNOSTIC = "AGGRESSIVE_EDGE_V6_DIAGNOSTIC"
SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V7_DIAGNOSTIC = "AGGRESSIVE_EDGE_V7_DIAGNOSTIC"
SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V8_DIAGNOSTIC = "AGGRESSIVE_EDGE_V8_DIAGNOSTIC"
SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V9_DIAGNOSTIC = "AGGRESSIVE_EDGE_V9_DIAGNOSTIC"
SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V10_DIAGNOSTIC = "AGGRESSIVE_EDGE_V10_DIAGNOSTIC"
SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V11_DIAGNOSTIC = "AGGRESSIVE_EDGE_V11_DIAGNOSTIC"
SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V12_DIAGNOSTIC = "AGGRESSIVE_EDGE_V12_DIAGNOSTIC"
SIGNAL_FILTER_MODE_MAIN_ADAPTIVE = "MAIN_ADAPTIVE"
MARKET_DATA_MODE_BASE = "BASE"
MARKET_DATA_MODE_MULTI_CONFIRM = "MULTI_CONFIRM"
MARKET_DATA_MODE_MULTI_LEAD = "MULTI_LEAD"
PRICE_SOURCE_MODE_MIXED = "MIXED"
PRICE_SOURCE_MODE_CHAINLINK_ONLY = "CHAINLINK_ONLY"
PRICE_SOURCE_MODE_FALLBACK_ONLY = "FALLBACK_ONLY"
ANTI_BOT_GUARD_MODE_NONE = "NONE"
ANTI_BOT_GUARD_MODE_ENABLED = "ANTI_BOT_GUARD"
CROSSING_PAPER_ID = "MAIN_OPTIMIZED_CROSSING"
CROSSING_PAPER_NAME = "主账户（优化版）· 方向筛选候选"
CROSSING_CONTROL_ID = "MAIN_OPTIMIZED_CROSSING_20"
CROSSING_PAPER_NAMES = {
    CROSSING_PAPER_ID: CROSSING_PAPER_NAME,
    CROSSING_CONTROL_ID: "主账户（优化版）· 方向筛选 $20 对照",
}
# 单位为美元。两组只改变滚动 24 小时可承受的净亏损，单次买入均含费最多 5 美元。
CROSSING_LOSS_LIMITS = {CROSSING_PAPER_ID: 8.0, CROSSING_CONTROL_ID: 20.0}
CALIBRATED_PAPER_ID = "MAIN_OPTIMIZED_CALIBRATED"
CALIBRATED_PAPER_NAME = "主账户（优化版）· 概率校准候选"
# 仅模拟，沿用原候选滚动 24 小时 8 美元亏损额度，独立计算占用。
CALIBRATED_LOSS_LIMIT = 8.0
FORECAST_PAPER_ID = "FORECAST_PAPER"
FORECAST_PAPER_NAME = "本局方向预测"
FORECAST_EARLY_PAPER_ID = "FORECAST_EARLY_PAPER"
FORECAST_LIMIT_060_PAPER_ID = "FORECAST_LIMIT_060_PAPER"
FORECAST_LIMIT_CONTROL_PAPER_ID = "FORECAST_LIMIT_CONTROL_PAPER"
FORECAST_PAPER_NAMES = {
    FORECAST_PAPER_ID: FORECAST_PAPER_NAME,
    FORECAST_EARLY_PAPER_ID: "本局方向预测（提前1分钟对照）",
    FORECAST_LIMIT_060_PAPER_ID: "本局方向预测（60美分限价版）",
    FORECAST_LIMIT_CONTROL_PAPER_ID: "本局方向预测（60美分实验对照组）",
}


@dataclass(frozen=True)
class StrategyVariant:
    """策略实验组合；用于隔离账户并行跑 Paper 对照组。"""

    variant_id: str
    strategy_family: str
    order_type: str
    target_code_completion: str
    target_report_alignment: str
    role: str
    single_entry_mode: str = SINGLE_ENTRY_MODE_LEGACY
    signal_side_mode: str = SIGNAL_SIDE_MODE_BASE
    signal_filter_mode: str = SIGNAL_FILTER_MODE_NONE
    market_data_mode: str = MARKET_DATA_MODE_BASE
    price_source_mode: str = PRICE_SOURCE_MODE_MIXED
    anti_bot_guard_mode: str = ANTI_BOT_GUARD_MODE_NONE

    @property
    def combo(self) -> str:
        if self.variant_id == CALIBRATED_PAPER_ID:
            return CALIBRATED_PAPER_NAME
        if self.variant_id in CROSSING_PAPER_NAMES:
            return CROSSING_PAPER_NAMES[self.variant_id]
        if self.variant_id in FORECAST_PAPER_NAMES:
            return FORECAST_PAPER_NAMES[self.variant_id]
        if self.variant_id == "MAIN_TP_SL":
            return "主账户止盈止损"
        if self.variant_id == "MAIN_OPTIMIZED":
            return "主账户（优化版）"
        if self.variant_id == "MAIN_OPTIMIZED_FAST":
            return "主账户（优化极速赚钱版）"
        if self.variant_id == "MAIN_OPTIMIZED_PLUS":
            return "主账户（优化进阶版）"
        if self.variant_id == "MAIN_ADAPTIVE":
            return "主账户自适应成长版"
        if self.variant_id == "VALUE_CONFIRM_V1":
            return "价值确认 V1"
        suffixes: list[str] = []
        if self.market_data_mode != MARKET_DATA_MODE_BASE:
            suffixes.append(self.market_data_mode)
        if self.price_source_mode != PRICE_SOURCE_MODE_MIXED:
            suffixes.append(self.price_source_mode)
        if self.anti_bot_guard_mode != ANTI_BOT_GUARD_MODE_NONE:
            suffixes.append(self.anti_bot_guard_mode)
        data_suffix = f" {' '.join(suffixes)}" if suffixes else ""
        if (
            self.strategy_family == STRATEGY_FAMILY_SINGLE
            and self.order_type == ORDER_TYPE_FAK
            and self.single_entry_mode != SINGLE_ENTRY_MODE_LEGACY
        ):
            entry_suffix = f" {self.single_entry_mode}"
        else:
            entry_suffix = ""
        signal_suffix = " Reverse" if self.signal_side_mode == SIGNAL_SIDE_MODE_REVERSE else ""
        if self.signal_filter_mode == SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE:
            filter_suffix = " Aggressive Edge"
        elif self.signal_filter_mode == SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V1:
            filter_suffix = " Aggressive Edge V1"
        elif self.signal_filter_mode == SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V2:
            filter_suffix = " Aggressive Edge V2"
        elif self.signal_filter_mode == SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V3:
            filter_suffix = " Aggressive Edge V3"
        elif self.signal_filter_mode == SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_DIAGNOSTIC:
            filter_suffix = " Aggressive Edge Diagnostic"
        elif self.signal_filter_mode == SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V4_DIAGNOSTIC:
            filter_suffix = " Aggressive Edge V4 Diagnostic"
        elif self.signal_filter_mode == SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V5_DIAGNOSTIC:
            filter_suffix = " Aggressive Edge V5 Diagnostic"
        elif self.signal_filter_mode == SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V6_DIAGNOSTIC:
            filter_suffix = " Aggressive Edge V6 Diagnostic"
        elif self.signal_filter_mode == SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V7_DIAGNOSTIC:
            filter_suffix = " Aggressive Edge V7 Diagnostic"
        elif self.signal_filter_mode == SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V8_DIAGNOSTIC:
            filter_suffix = " Aggressive Edge V8 Learning Diagnostic"
        elif self.signal_filter_mode == SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V9_DIAGNOSTIC:
            filter_suffix = " Aggressive Edge V9 M1 Guard Diagnostic"
        elif self.signal_filter_mode == SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V10_DIAGNOSTIC:
            filter_suffix = " Aggressive Edge V10 Up Reversal Guard Diagnostic"
        elif self.signal_filter_mode == SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V11_DIAGNOSTIC:
            filter_suffix = " Aggressive Edge V11 Depth Momentum Diagnostic"
        elif self.signal_filter_mode == SIGNAL_FILTER_MODE_AGGRESSIVE_EDGE_V12_DIAGNOSTIC:
            filter_suffix = " Aggressive Edge V12 Reversal Guard Diagnostic"
        else:
            filter_suffix = ""
        return f"{self.strategy_family} + {self.order_type}{entry_suffix}{data_suffix}{signal_suffix}{filter_suffix}"


VALUE_CONFIRM_VARIANT_ID = "VALUE_CONFIRM_V1"
SIGNAL_FILTER_MODE_VALUE_CONFIRM = "VALUE_CONFIRM_V1"

STRATEGY_VARIANTS: tuple[StrategyVariant, ...] = (
    StrategyVariant("MAIN_OPTIMIZED", STRATEGY_FAMILY_SINGLE, ORDER_TYPE_FAK,
                    "已实现", "待前向验证", "独立 Paper：同源 TWAP、费用与波动约束",
                    signal_filter_mode="MAIN_OPTIMIZED"),
    StrategyVariant("MAIN_ADAPTIVE", STRATEGY_FAMILY_SINGLE, ORDER_TYPE_FAK,
                    "已实现", "待前向验证", "独立 Paper：以主账户（优化版）历史样本为种子，持续校准分数并成长",
                    signal_filter_mode=SIGNAL_FILTER_MODE_MAIN_ADAPTIVE),
    StrategyVariant("MAIN_OPTIMIZED_FAST", STRATEGY_FAMILY_SINGLE, ORDER_TYPE_FAK,
                    "已实现", "待前向验证", "独立 Paper：优化版复盘后的费用与入场效率实验，不保证盈利速度",
                    signal_filter_mode="MAIN_OPTIMIZED_FAST"),
    StrategyVariant("MAIN_OPTIMIZED_PLUS", STRATEGY_FAMILY_SINGLE, ORDER_TYPE_FAK,
                    "已实现", "待前向验证", "独立 Paper：优化版同源信号，限制同一期反手与急涨追涨",
                    signal_filter_mode="MAIN_OPTIMIZED_PLUS"),
)

# Retired implementations have no runnable registration and cannot create accounts.
DEPRECATED_STRATEGY_VARIANT_IDS = frozenset({"MAIN_TP_SL", "VALUE_CONFIRM_V1"})

# Enabled explicitly by the Paper deployment. A blank selector preserves existing accounts.
CALIBRATED_PAPER_VARIANT = StrategyVariant(
    CALIBRATED_PAPER_ID, STRATEGY_FAMILY_SINGLE, ORDER_TYPE_FAK,
    "已实现", "待前向验证", "仅模拟 · 原优化版首个信号，按官方结果校准概率，独立验证盘口与成交后价格",
    signal_filter_mode=CALIBRATED_PAPER_ID,
)
CROSSING_PAPER_VARIANT = StrategyVariant(
    CROSSING_PAPER_ID, STRATEGY_FAMILY_SINGLE, ORDER_TYPE_FAK,
    "已实现", "待前向验证", "仅模拟 · 近30秒现价变化与买入方向一致，60秒均价仍在开盘线另一侧",
    signal_filter_mode=CROSSING_PAPER_ID,
)
CROSSING_CONTROL_VARIANT = replace(
    CROSSING_PAPER_VARIANT, variant_id=CROSSING_CONTROL_ID,
    role="仅模拟 · 方向条件与原候选相同，每笔最多 $5，滚动 24 小时亏损额度 $20",
)
FORECAST_PAPER_VARIANT = StrategyVariant(
    FORECAST_PAPER_ID, STRATEGY_FAMILY_SINGLE, ORDER_TYPE_FAK,
    "已实现", "待前向验证", "仅 Paper · 按本局方向和成交成本买入，持续判断持有或提前卖出",
    signal_filter_mode=FORECAST_PAPER_ID,
)
FORECAST_EARLY_PAPER_VARIANT = replace(
    FORECAST_PAPER_VARIANT, variant_id=FORECAST_EARLY_PAPER_ID,
    signal_filter_mode=FORECAST_EARLY_PAPER_ID,
    role="仅 Paper · 最早从剩 4 分钟开始买入，独立核算提前入场的扣费收益",
)
FORECAST_LIMIT_060_PAPER_VARIANT = replace(
    FORECAST_PAPER_VARIANT, variant_id=FORECAST_LIMIT_060_PAPER_ID,
    signal_filter_mode=FORECAST_LIMIT_060_PAPER_ID,
    role="仅 Paper · 原买入限价最多 60 美分，从已实现净值高点起共用 10 美元回撤预算",
)
FORECAST_LIMIT_CONTROL_PAPER_VARIANT = replace(
    FORECAST_PAPER_VARIANT, variant_id=FORECAST_LIMIT_CONTROL_PAPER_ID,
    signal_filter_mode=FORECAST_LIMIT_CONTROL_PAPER_ID,
    role="仅 Paper · 沿用原版买价，与 60 美分限价版同期开始，采用相同仓位与回撤预算",
)


def active_strategy_variants() -> tuple[StrategyVariant, ...]:
    """独立 Paper 策略；原主账户由原运行器管理。"""

    return tuple(variant for variant in STRATEGY_VARIANTS if variant.variant_id not in DEPRECATED_STRATEGY_VARIANT_IDS)


def selected_strategy_variants(raw_variant_ids: str | None) -> tuple[StrategyVariant, ...]:
    """按配置筛选实验组合；空值代表启用全部策略实验组合。"""

    raw = str(raw_variant_ids or "").strip()
    if not raw:
        return active_strategy_variants()
    wanted = {item.strip().upper().replace("-", "_") for item in raw.split(",") if item.strip()}
    if not wanted:
        return active_strategy_variants()
    # 已淘汰组合：为兼容旧配置，这里静默忽略历史 variant_id。
    wanted = wanted.difference(DEPRECATED_STRATEGY_VARIANT_IDS)
    if not wanted:
        return tuple()
    available = (*STRATEGY_VARIANTS, FORECAST_PAPER_VARIANT, FORECAST_EARLY_PAPER_VARIANT,
                 FORECAST_LIMIT_060_PAPER_VARIANT, FORECAST_LIMIT_CONTROL_PAPER_VARIANT,
                 CROSSING_PAPER_VARIANT, CROSSING_CONTROL_VARIANT, CALIBRATED_PAPER_VARIANT)
    by_id = {variant.variant_id: variant for variant in available}
    unknown = sorted(wanted.difference(by_id))
    if unknown:
        allowed = ", ".join(sorted(by_id))
        raise ValueError(f"unknown strategy experiment variants: {', '.join(unknown)}; allowed: {allowed}")
    return tuple(variant for variant in available if variant.variant_id in wanted)
