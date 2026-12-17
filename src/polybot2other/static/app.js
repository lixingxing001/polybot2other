// Keep the page selection when a strategy refreshes its table or replaces the entire panel.
function mountLedgerPagination(root) {
  const perPage = 10;
  const listSelector = [
    "tbody", "#tail-live-history", "#paper-execution-events", "#managed-execution-events",
    "#managed-quarantine-status ul", "#live-terminal-lines", "#market-llm-terminal-lines",
    ".market-candidate-list", ".market-recommendation-list", "#polymarket-incident-list",
  ].join(",");
  const existingPagers = new Set(["recent-orders", "recent-trades", "sample-recent-v7"]);
  const pages = new Map();
  const active = new Map();

  function tableSignature(table) {
    return table.tHead?.textContent || "";
  }

  function keyFor(list) {
    if (list.id) return list.id;
    const owner = list.closest('[id]:not([id=""])') || root;
    const family = list.closest("[data-family]");
    const scope = family || owner;
    if (list.tagName !== "TBODY") return [owner.id, list.className, list.tagName].join("/");
    const table = list.parentElement;
    const heading = tableSignature(table);
    const peers = [...scope.querySelectorAll("table")].filter(other => tableSignature(other) === heading);
    return [owner.id, family?.dataset.family, heading, peers.indexOf(table)].join("/");
  }

  function createControls(key, list) {
    const nav = document.createElement("nav");
    nav.className = "ledger-pager";
    nav.setAttribute("aria-label", (list.closest("[aria-label]")?.getAttribute("aria-label") || "记录") + "分页");
    const info = document.createElement("span");
    const button = (label, step) => {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = label;
      b.addEventListener("click", () => {
        pages.set(key, (pages.get(key) || 1) + step);
        render(active.get(key).list);
      });
      return b;
    };
    const prev = button("上一页", -1), next = button("下一页", 1);
    nav.append(prev, info, next);
    return {nav, prev, info, next, list};
  }

  function render(list) {
    if (existingPagers.has(list.id) || !root.contains(list)) return;
    const isTable = list.tagName === "TBODY";
    const rows = [...list.children];
    // The expandable detail belongs on the same page as its strategy.
    const detailSelector = ".experiment-detail-row, .order-detail-row";
    const total = rows.filter(row => !row.matches(detailSelector)).length;
    if (total <= perPage && !pages.size) return;
    const key = keyFor(list);
    if (total <= perPage && !pages.has(key)) return;
    const count = Math.max(1, Math.ceil(total / perPage));
    const page = Math.max(1, Math.min(pages.get(key) || 1, count));
    pages.set(key, page);
    let index = -1;
    for (const row of rows) {
      if (!row.matches(detailSelector)) index++;
      row.toggleAttribute("data-page-hidden", index >= 0 && Math.floor(index / perPage) !== page - 1);
    }
    list.toggleAttribute("data-paged", count > 1);
    if (count === 1) {
      active.get(key)?.nav.remove();
      active.delete(key);
      return;
    }
    const controls = active.get(key) || createControls(key, list);
    controls.list = list;
    active.set(key, controls);
    const label = "第 " + page + " / " + count + " 页 · 共 " + total + " 条";
    if (controls.info.textContent !== label) controls.info.textContent = label;
    controls.prev.disabled = page === 1;
    controls.next.disabled = page === count;
    const table = isTable ? list.parentElement : null;
    const wrapper = table?.parentElement;
    const anchor = wrapper?.matches(".table-wrap, .split-scroll, .james-scroll, .copy-scroller, .table-scroll, .scroll")
      ? wrapper : (table || list);
    if (anchor.nextElementSibling !== controls.nav) anchor.after(controls.nav);
  }

  const observer = new MutationObserver(changes => {
    const dirty = new Set();
    for (const change of changes) {
      const parent = change.target;
      if (parent.nodeType !== 1 || parent.closest(".ledger-pager")) continue;
      if (parent.matches(listSelector)) dirty.add(parent);
      for (const added of change.addedNodes) {
        if (added.nodeType !== 1 || added.matches(".ledger-pager")) continue;
        if (added.matches(listSelector)) dirty.add(added);
        added.querySelectorAll(listSelector).forEach(list => dirty.add(list));
      }
    }
    dirty.forEach(render);
    for (const [key, item] of active) {
      if (root.contains(item.list)) continue;
      item.nav.remove();
      active.delete(key);
    }
  });
  observer.observe(root, {childList: true, subtree: true});
  root.querySelectorAll(listSelector).forEach(render);
}

const money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const number = new Intl.NumberFormat("en-US", { maximumFractionDigits: 4 });

const ids = {
  navItems: Array.from(document.querySelectorAll("[data-nav-page]")),
  botPage: document.getElementById("bot-page"),
  marketPage: document.getElementById("market-page"),
  samplePage: document.getElementById("sample-page"),
  statusPage: document.getElementById("status-page"),
  polymarketStatusPill: document.getElementById("polymarket-status-pill"),
  polymarketStatusMeta: document.getElementById("polymarket-status-meta"),
  polymarketStatusOfficial: document.getElementById("polymarket-status-official"),
  polymarketStatusRefresh: document.getElementById("polymarket-status-refresh"),
  polymarketStatusSummary: document.getElementById("polymarket-status-summary"),
  polymarketIncidentMeta: document.getElementById("polymarket-incident-meta"),
  polymarketIncidentList: document.getElementById("polymarket-incident-list"),
  polymarketStatusDiagnostics: document.getElementById("polymarket-status-diagnostics"),
  sampleProgressMeta: document.getElementById("sample-progress-meta"),
  sampleProgressSummary: document.getElementById("sample-progress-summary"),
  sampleProgressBars: document.getElementById("sample-progress-bars"),
  sampleProgressCards: document.getElementById("sample-progress-cards"),
  sampleVersion: document.getElementById("sample-version"),
  sampleDirectionStats: document.getElementById("sample-direction-stats"),
  sampleBucketStats: document.getElementById("sample-bucket-stats"),
  sampleRecentMeta: document.getElementById("sample-recent-meta"),
  sampleRecentPrevPage: document.getElementById("sample-recent-prev-page"),
  sampleRecentPageInfo: document.getElementById("sample-recent-page-info"),
  sampleRecentNextPage: document.getElementById("sample-recent-next-page"),
  sampleRecentV7: document.getElementById("sample-recent-v7"),
  runtime: document.getElementById("runtime-pill"),
  btcRuntimeToggle: document.getElementById("btc-runtime-toggle"),
  btcRuntimeStatus: document.getElementById("btc-runtime-status"),
  marketLlmTerminalMeta: document.getElementById("market-llm-terminal-meta"),
  marketLlmTerminalLines: document.getElementById("market-llm-terminal-lines"),
  marketScoutMeta: document.getElementById("market-scout-meta"),
  marketScoutSummary: document.getElementById("market-scout-summary"),
  marketConfigToggle: document.getElementById("market-config-toggle"),
  marketConfigPanel: document.getElementById("market-config-panel"),
  marketScannerToggle: document.getElementById("market-scanner-toggle"),
  marketLlmToggle: document.getElementById("market-llm-toggle"),
  marketEvidenceToggle: document.getElementById("market-evidence-toggle"),
  marketPaperAutoToggle: document.getElementById("market-paper-auto-toggle"),
  marketPaperProbeToggle: document.getElementById("market-paper-probe-toggle"),
  marketLiveAutoToggle: document.getElementById("market-live-auto-toggle"),
  marketSaveSettings: document.getElementById("market-save-settings"),
  marketLlmModel: document.getElementById("market-llm-model"),
  marketInitialBalance: document.getElementById("market-initial-balance"),
  marketStakeDollars: document.getElementById("market-stake-dollars"),
  marketMaxOpenPositions: document.getElementById("market-max-open-positions"),
  marketProbeMaxOpenPositions: document.getElementById("market-probe-max-open-positions"),
  marketProbeMinConfidence: document.getElementById("market-probe-min-confidence"),
  marketProbeMinSelectionScore: document.getElementById("market-probe-min-selection-score"),
  marketMaxDailyLoss: document.getElementById("market-max-daily-loss"),
  marketMinConfidence: document.getElementById("market-min-confidence"),
  marketMaxEntryPrice: document.getElementById("market-max-entry-price"),
  marketMaxSpread: document.getElementById("market-max-spread"),
  marketScanInterval: document.getElementById("market-scan-interval"),
  marketAnalyzeTopN: document.getElementById("market-analyze-top-n"),
  marketEvidenceMaxMarkets: document.getElementById("market-evidence-max-markets"),
  marketEvidenceResultsPerMarket: document.getElementById("market-evidence-results-per-market"),
  marketEvidenceTimeout: document.getElementById("market-evidence-timeout"),
  marketEvidenceTtl: document.getElementById("market-evidence-ttl"),
  marketPaperAccount: document.getElementById("market-paper-account"),
  marketCandidates: document.getElementById("market-candidates"),
  marketAnalysis: document.getElementById("market-analysis"),
  marketRecommendation: document.getElementById("market-recommendation"),
  marketPaperOrdersHead: document.getElementById("market-paper-orders-head"),
  marketPaperOrders: document.getElementById("market-paper-orders"),
  marketPaperOrdersMeta: document.getElementById("market-paper-orders-meta"),
  marketPaperOrdersRefresh: document.getElementById("market-paper-orders-refresh"),
  marketPaperOrderFieldOptions: document.getElementById("market-paper-order-field-options"),
  marketLiveOrders: document.getElementById("market-live-orders"),
  marketLiveOrdersMeta: document.getElementById("market-live-orders-meta"),
  paperPauseToggle: document.getElementById("paper-pause-toggle"),
  liveEnabled: document.getElementById("live-enabled"),
  liveStatus: document.getElementById("live-status"),
  liveStrategyId: document.getElementById("live-strategy-id"),
  liveInitialBalance: document.getElementById("live-initial-balance"),
  liveStakeDollars: document.getElementById("live-stake-dollars"),
  liveMaxOpenTrades: document.getElementById("live-max-open-trades"),
  liveMaxEntryPrice: document.getElementById("live-max-entry-price"),
  liveMaxDailyLoss: document.getElementById("live-max-daily-loss"),
  liveMaxTotalDrawdown: document.getElementById("live-max-total-drawdown"),
  liveRetryCount: document.getElementById("live-retry-count"),
  liveRetryDelayMs: document.getElementById("live-retry-delay-ms"),
  livePaperStopWinTakeProfitPct: document.getElementById("live-paper-stop-win-take-profit-pct"),
  livePaperStopWinEstimate: document.getElementById("live-paper-stop-win-estimate"),
  liveStopWinSettings: document.getElementById("live-stop-win-settings"),
  liveComplianceAck: document.getElementById("live-compliance-ack"),
  liveFallbackSources: Array.from(document.querySelectorAll("[data-live-fallback-source]")),
  liveSettingsToggle: document.getElementById("live-settings-toggle"),
  liveSettingsPanel: document.getElementById("live-settings-panel"),
  liveSaveSettings: document.getElementById("live-save-settings"),
  liveReloadCredentials: document.getElementById("live-reload-credentials"),
  livePreflight: document.getElementById("live-preflight"),
  liveDoctor: document.getElementById("live-doctor"),
  liveOnce: document.getElementById("live-once"),
  liveOpenOrdersRefresh: document.getElementById("live-open-orders-refresh"),
  liveEmergencyStop: document.getElementById("live-emergency-stop"),
  liveGateStatus: document.getElementById("live-gate-status"),
  liveReadiness: document.getElementById("live-readiness"),
  livePreflightResult: document.getElementById("live-preflight-result"),
  liveDoctorResult: document.getElementById("live-doctor-result"),
  liveOnceResult: document.getElementById("live-once-result"),
  liveTerminalLines: document.getElementById("live-terminal-lines"),
  accountScopeSelect: document.getElementById("account-scope-select"),
  accountScopeLabel: document.getElementById("account-scope-label"),
  accountScopeSource: document.getElementById("account-scope-source"),
  totalEquity: document.getElementById("total-equity"),
  totalPnl: document.getElementById("total-pnl"),
  unrealizedPnl: document.getElementById("unrealized-pnl"),
  cashBalance: document.getElementById("cash-balance"),
  reservedCash: document.getElementById("reserved-cash"),
  openRisk: document.getElementById("open-risk"),
  winRate: document.getElementById("win-rate"),
  maxDrawdown: document.getElementById("max-drawdown"),
  lastTick: document.getElementById("last-tick"),
  markets: document.getElementById("markets"),
  strategyExperimentMeta: document.getElementById("strategy-experiment-meta"),
  strategyExperimentSummary: document.getElementById("strategy-experiment-summary"),
  strategyExperiments: document.getElementById("strategy-experiments"),
  openDataScope: document.getElementById("open-data-scope"),
  openTrades: document.getElementById("open-trades"),
  openTradesHead: document.getElementById("open-trades-head"),
  openFieldOptions: document.getElementById("open-field-options"),
  orderDataScope: document.getElementById("order-data-scope"),
  recentOrders: document.getElementById("recent-orders"),
  recentOrdersHead: document.getElementById("recent-orders-head"),
  orderFieldOptions: document.getElementById("order-field-options"),
  recentDataScope: document.getElementById("recent-data-scope"),
  recentTrades: document.getElementById("recent-trades"),
  recentTradesHead: document.getElementById("recent-trades-head"),
  recentFieldOptions: document.getElementById("recent-field-options"),
  recentStartTime: document.getElementById("recent-start-time"),
  recentEndTime: document.getElementById("recent-end-time"),
  applyRecentFilter: document.getElementById("apply-recent-filter"),
  resetRecentFilter: document.getElementById("reset-recent-filter"),
  recentSummary: document.getElementById("recent-summary"),
  openCount: document.getElementById("open-count"),
  orderCount: document.getElementById("order-count"),
  tradeCount: document.getElementById("trade-count"),
  orderPrevPage: document.getElementById("order-prev-page"),
  orderPageInfo: document.getElementById("order-page-info"),
  orderNextPage: document.getElementById("order-next-page"),
  orderStatusFilter: document.getElementById("order-status-filter"),
  cancelCurrentOrders: document.getElementById("cancel-current-orders"),
  cancelAllOrders: document.getElementById("cancel-all-orders"),
  recentPrevPage: document.getElementById("recent-prev-page"),
  recentPageInfo: document.getElementById("recent-page-info"),
  recentNextPage: document.getElementById("recent-next-page"),
  chart: document.getElementById("equity-chart"),
  chartTooltip: document.getElementById("equity-tooltip"),
  paperOnly: document.getElementById("paper-only"),
  tickButton: document.getElementById("tick-button"),
};

const MARKET_WS = "wss://ws-subscriptions-clob.polymarket.com/ws/market";
const RTDS_WS = "wss://ws-live-data.polymarket.com";
const OKX_WS = "wss://ws.okx.com:8443/ws/v5/public";
const BINANCE_MARKET_WS = "wss://stream.binance.com:9443/ws/btcusdt@ticker";
const MARKET_PING_MS = 10_000;
const RTDS_PING_MS = 5_000;
const OKX_PING_MS = 20_000;
const SNAPSHOT_POST_MS = 1_000;
const STATUS_POLL_MS = 2_000;
const STATUS_STREAM_STALE_MS = 4_000;
const STATUS_REQUEST_TIMEOUT_MS = 15_000;
const STATUS_STREAM_TIMEOUT_MS = 30_000;
const STATUS_BACKLOG_MS = 15_000;
const POLYMARKET_STATUS_REFRESH_MS = 30_000;
const RECENT_PAGE_SIZE = 100;
const ORDER_PAGE_SIZE = 20;
const TABLE_PAGE_SIZE = 10;
const CHART_RENDER_INTERVAL_MS = 5_000;
const EQUITY_CURVE_DAYS = 90;
const EQUITY_CURVE_MAX_POINTS = 1200;
const EQUITY_CURVE_REFRESH_MS = 30_000;
const METRIC_ANIMATION_MS = 360;
const RECENT_SKELETON_ROWS = 8;
const LIVE_LOG_LIMIT = 80;
const MARKET_LLM_LOG_LIMIT = 120;
const MARKET_LLM_TERMINAL_POLL_MS = 2_000;
const MARKET_SCOUT_STATE_POLL_MS = 5_000;
const REALTIME_SIGNAL_EVENT_LIMIT = 80;
const REALTIME_SIGNAL_RECENT_WINDOW_MS = 10_000;
const TABLE_INTERACTION_HOLD_MS = 500;
const LIVE_COPY_HOLD_MS = 900;
const SNAPSHOT_LEADER_KEY = "polybot2other:snapshot-leader";
const SNAPSHOT_LEADER_TTL_MS = 2_500;
const TAB_ID = `${Date.now()}-${Math.random().toString(16).slice(2)}`;
const FIELD_STORAGE_KEYS = {
  open: "polybot2other:open-trade-fields",
  order: "polybot2other:order-fields",
  recent: "polybot2other:recent-trade-fields",
  marketPaperOrder: "polybot2other:market-paper-order-fields:v2",
};
const APP_PAGE_KEYS = new Set(["bot", "copy", "kelly", "status"]);
const SAMPLE_VERSION_STORAGE_KEY = "polybot2other:sample-version:v12";
const SAMPLE_DEFAULT_VERSION = "V12";
const SAMPLE_VERSION_KEYS = ["V12", "V11", "V10", "V9", "V8", "V7", "V6", "V5", "V4"];
const SAMPLE_DIAGNOSTIC_SOURCE_VARIANT_ID = "SINGLE_FAK_AGGRESSIVE_EDGE_DIAGNOSTIC";
const SAMPLE_VERSION_VARIANT_IDS = {
  // 样本页统一读取同一个诊断数据池，避免不同版本各自建库导致样本口径不一致。
  V4: SAMPLE_DIAGNOSTIC_SOURCE_VARIANT_ID,
  V5: SAMPLE_DIAGNOSTIC_SOURCE_VARIANT_ID,
  V6: SAMPLE_DIAGNOSTIC_SOURCE_VARIANT_ID,
  V7: SAMPLE_DIAGNOSTIC_SOURCE_VARIANT_ID,
  V8: SAMPLE_DIAGNOSTIC_SOURCE_VARIANT_ID,
  V9: SAMPLE_DIAGNOSTIC_SOURCE_VARIANT_ID,
  V10: SAMPLE_DIAGNOSTIC_SOURCE_VARIANT_ID,
  V11: SAMPLE_DIAGNOSTIC_SOURCE_VARIANT_ID,
  V12: SAMPLE_DIAGNOSTIC_SOURCE_VARIANT_ID,
};
const SAMPLE_VERSION_FALLBACK_VARIANT_IDS = {
  // 统一样本池缺失时才使用旧的独立诊断组合兜底，正常页面统计不走这些来源。
  V4: "SINGLE_FAK_AGGRESSIVE_EDGE_V4_DIAGNOSTIC",
  V5: "SINGLE_FAK_AGGRESSIVE_EDGE_V5_DIAGNOSTIC",
  V6: "SINGLE_FAK_AGGRESSIVE_EDGE_V6_DIAGNOSTIC",
  V7: "SINGLE_FAK_AGGRESSIVE_EDGE_V7_DIAGNOSTIC",
  V8: "SINGLE_FAK_AGGRESSIVE_EDGE_V8_DIAGNOSTIC",
  V9: "SINGLE_FAK_AGGRESSIVE_EDGE_V9_DIAGNOSTIC",
  V10: "SINGLE_FAK_AGGRESSIVE_EDGE_V10_DIAGNOSTIC",
  V11: "SINGLE_FAK_AGGRESSIVE_EDGE_V11_DIAGNOSTIC",
  V12: "SINGLE_FAK_AGGRESSIVE_EDGE_V12_DIAGNOSTIC",
};
const SAMPLE_REVIEW_TARGET = 80;
const SAMPLE_STABILITY_TARGET = 100;
const SAMPLE_RECENT_PAGE_SIZE = 8;
const DEPRECATED_STRATEGY_VARIANT_IDS = new Set([
  "PAIR_FAK",
  "PAIR_FAK_MULTI_CONFIRM",
  "PAIR_FAK_MULTI_LEAD",
  "PAIR_GTC",
  "PAIR_GTD",
  "PAIR_POST_ONLY",
  "REALTIME_MAKER_POST_ONLY",
  "SINGLE_POST_ONLY",
  "SINGLE_GTD",
  "LLM_SUPER_AGENT_PAPER",
  "SINGLE_GTC",
  "SINGLE_FAK_STRICT",
  "SINGLE_FAK_MULTI_LEAD",
  "SINGLE_FAK_MULTI_CONFIRM",
  "SINGLE_FAK_AGGRESSIVE_EDGE",
  "SINGLE_FAK_AGGRESSIVE_EDGE_V1",
  "SINGLE_FAK_AGGRESSIVE_EDGE_V2",
  "SINGLE_FAK_AGGRESSIVE_EDGE_V3",
]);
const ORDER_STATUS_LABELS = {
  PENDING: "待官方确认",
  RESTING: "挂单中",
  PARTIAL_RESTING: "部分成交挂单",
  FILLED: "完全成交",
  PARTIAL: "部分成交",
  CANCELED: "已取消",
  EXPIRED: "已过期",
  REJECTED: "已拒绝",
};
const TRADE_STATUS_LABELS = {
  OPEN: "持仓中",
  SETTLED: "已结算",
  PENDING_SETTLEMENT: "等待官方结算",
};
const LIVE_REAL_DEFAULT_STRATEGY_ID = "SINGLE_FAK_REAL";
const LIVE_REAL_STOP_WIN_STRATEGY_ID = "SINGLE_FAK_REAL_STOP_WIN";
const LIVE_REAL_AGGRESSIVE_EDGE_STRATEGY_ID = "SINGLE_FAK_AGGRESSIVE_EDGE_REAL";
const LIVE_REAL_AGGRESSIVE_EDGE_V10_STRATEGY_ID = "SINGLE_FAK_AGGRESSIVE_EDGE_V10_REAL";
const LIVE_REAL_AGGRESSIVE_EDGE_V11_STRATEGY_ID = "SINGLE_FAK_AGGRESSIVE_EDGE_V11_REAL";
const LIVE_REAL_AGGRESSIVE_EDGE_V11_1_STRATEGY_ID = "SINGLE_FAK_AGGRESSIVE_EDGE_V11_1_REAL";
const LIVE_REAL_AGGRESSIVE_EDGE_V11_DOWN_ONLY_STRATEGY_ID = "SINGLE_FAK_AGGRESSIVE_EDGE_V11_DOWN_ONLY_REAL";
const LIVE_REAL_AGGRESSIVE_EDGE_V11_DOWN_ONLY_ACTIVE_STRATEGY_ID = "SINGLE_FAK_AGGRESSIVE_EDGE_V11_DOWN_ONLY_ACTIVE_REAL";
const LIVE_REAL_AGGRESSIVE_EDGE_V12_STRATEGY_ID = "SINGLE_FAK_AGGRESSIVE_EDGE_V12_REAL";

let activeMarket = null;
let activeAppPage = "bot";
let btcRuntimePaused = false;
let btcRuntimeSaving = false;
let marketSocket = null;
let priceSocket = null;
let okxSocket = null;
let binanceMarketSocket = null;
let marketPing = null;
let pricePing = null;
let okxPing = null;
let marketWsStatus = "waiting";
let priceWsStatus = "waiting";
let okxWsStatus = "waiting";
let binanceMarketWsStatus = "waiting";
let lastSnapshotPostMs = 0;
let snapshotInFlight = false;
let latestStatus = null;
let statusStream = null;
let lastStatusStreamAt = 0;
let lastStatusStreamSentAt = 0;
let lastStatusBacklogRestartAt = 0;
let lastStatusDeliveredAt = 0;
let lastStatusServerAt = 0;
let statusClockOffsetMs = null;
let statusClockUncertaintyMs = 0;
let statusStreamRevision = 0;
let statusRequest = null;
let statusReceived = false;
let statusNeedsAuxiliary = true;
let polymarketStatus = null;
let polymarketStatusInFlight = false;
let polymarketStatusLastFetchMs = 0;
let livePreflight = null;
let liveDoctor = null;
let liveOnce = null;
let liveLogRows = [];
const liveLogLastByKey = new Map();
let liveSettingsOpen = false;
const liveSettingsDirtyFields = new Set();
let recentRows = [];
let recentMeta = { limit: RECENT_PAGE_SIZE, offset: 0, loaded: 0, total: 0, has_more: false, start_at: null, end_at: null };
let recentSummary = null;
let recentPage = 1;
let recentFilters = { start_at: null, end_at: null };
let recentLoading = true;
let openDataScope = "main";
let orderDataScope = "main";
let recentDataScope = "main";
let accountScope = "main";
const EXIT_SETTLE_ID = "FORECAST_EXIT_SETTLE";
let exitSettlePaper = null;
let exitSettlePaperError = "";
let exitSettlePaperRequest = false;
let exitSettlePaperAttempt = 0;
let accountScopeOptionsKey = "";
let tableScopeOptionsKey = "";
let strategyTables = null;
let strategyTablesLoading = false;
let lastStrategyTablesFetchMs = 0;
let strategyOrderLimit = ORDER_PAGE_SIZE;
let strategyTradeLimit = RECENT_PAGE_SIZE;
let realtimeSignalState = createRealtimeSignalState();
let recentTransitionTimer = null;
let orderRows = [];
let orderStatusFilter = "all";
let orderMeta = { limit: ORDER_PAGE_SIZE, offset: 0, loaded: 0, total: 0, has_more: false, status_filter: orderStatusFilter };
let orderPage = 1;
let orderPageLoading = false;
let expandedOrderId = null;
let loadingOrderId = null;
const orderFillCache = new Map();
let expandedExperimentId = null;
let loadingExperimentId = null;
const experimentDetailCache = new Map();
let selectedSampleVersion = loadSampleVersion();
let sampleRecentPage = 1;
let sampleRecentRows = [];
let sampleRecentMeta = {
  version: selectedSampleVersion,
  limit: SAMPLE_RECENT_PAGE_SIZE,
  offset: 0,
  loaded: 0,
  total: 0,
  has_more: false,
  total_pages: 0,
};
let sampleRecentLoading = false;
let sampleRecentRequestId = 0;
let recentPageLoading = false;
let pageVisible = document.visibilityState !== "hidden";
let renderQueued = false;
let pendingRenderData = null;
let pendingRenderOptions = {};
let lastChartRenderMs = 0;
let lastOpenRenderKey = "";
let lastRecentRenderKey = "";
let lastOrderRenderKey = "";
let lastExperimentRenderKey = "";
let lastSampleProgressRenderKey = "";
let lastOpenRenderedScope = "";
let lastOpenRenderedCount = 0;
let pendingOpenRender = false;
let pendingOrderRender = false;
let pendingLiveGateRender = false;
let pendingLiveGateData = null;
let pendingLiveTerminalRender = false;
let pendingMarketTerminalRender = false;
let scopedRecentRefreshInFlight = false;
const tableInteractionHoldUntil = { open: 0, order: 0 };
const liveCopyHoldUntil = { gate: 0, terminal: 0 };
let marketLlmLogRows = [];
let marketLlmLatestSeq = 0;
let marketLlmTerminalLoading = false;
let marketLlmTerminalStatus = {};
let marketScoutState = null;
let marketScoutStateLoading = false;
let marketCandidateLastRenderSignature = "";
let marketCandidateMarketSignature = "";
let marketCandidateScrollTop = 0;
let marketSelectedCandidateSlug = "";
const marketSettingsDirtyFields = new Set();
let marketSettingsLoaded = false;
let marketConfigOpen = false;
let equityCurveRows = [];
let equityCurveMeta = {};
let lastEquityCurveFetchMs = 0;
let equityCurveInFlight = false;
let equityCurvePendingForce = false;
let currentChartRows = [];
let chartHoverX = null;
let chartHoverQueued = false;
const metricAnimations = new Map();
let quotes = {};
let untaggedPriceBatchCount = 0;
let priceState = {
  chainlink: null,
  chainlink_updated_ms: null,
  binance: null,
  binance_updated_ms: null,
  binance_market: null,
  binance_market_updated_ms: null,
  okx: null,
  okx_updated_ms: null,
  target_price: null,
  target_price_source: null,
  target_price_fallback: false,
  target_price_updated_ms: null,
  source: null,
};

const openTradeFields = [
  { key: "live_sell_action", label: "操作", render: (row) => liveSellButton(row) },
  { key: "position_state", label: "状态", render: (row) => positionStateText(row) },
  { key: "strategy_type", label: "策略", render: (row) => safe(row.strategy_type) },
  { key: "side", label: "方向", render: (row) => `<span class="${sideClass(row.side)}">${safe(row.side)}</span>` },
  { key: "stake", label: "本金", render: (row) => fmtMoneyCell(row.stake) },
  { key: "entry_price", label: "买入价", render: (row) => fmtNumberCell(row.entry_price, 4) },
  { key: "entry_probability_pct", label: "买入概率", render: (row) => fmtPctCell(row.entry_probability_pct) },
  { key: "shares", label: "份额", render: (row) => fmtNumberCell(row.shares, 6) },
  { key: "current_bid", label: "当前买一", render: (row) => positionNumberCell(row, "current_bid", 4) },
  { key: "current_ask", label: "当前卖一", render: (row) => positionNumberCell(row, "current_ask", 4) },
  { key: "exit_value", label: "可退出回款", render: (row) => positionMoneyCell(row, "exit_value") },
  { key: "unrealized_pnl", label: "未实现盈亏", render: (row) => positionSignedMoneyCell(row, "unrealized_pnl") },
  { key: "unrealized_roi_pct", label: "未实现ROI", render: (row) => positionSignedPctCell(row, "unrealized_roi_pct") },
  { key: "max_payout", label: "最大回款", render: (row) => fmtMoneyCell(row.max_payout) },
  { key: "max_profit", label: "最大盈利", render: (row) => fmtSignedMoneyCell(row.max_profit) },
  { key: "max_loss", label: "最大亏损", render: (row) => fmtMoneyCell(row.max_loss) },
  { key: "target_price", label: "目标价", render: (row) => fmtMoneyCell(row.target_price) },
  { key: "current_price", label: "当前价", render: (row) => positionMoneyCell(row, "current_price") },
  { key: "current_distance_bps", label: "距离bps", render: (row) => positionSignedBpsCell(row, "current_distance_bps") },
  { key: "opened_at", label: "开仓时间", render: (row) => fmtDateTimeCell(row.opened_at) },
  { key: "ends_at", label: "到期", render: (row) => fmtDateTimeCell(row.ends_at) },
  { key: "left", label: "剩余", render: (row) => safe(fmtLeft(row.ends_at)) },
  { key: "round_id", label: "市场", render: (row) => marketLinkCell(row), cellClass: "mono-cell" },
  { key: "quote_source", label: "报价源", render: (row) => safe(row.quote_source) },
  { key: "exit_note", label: "退出标记", render: (row) => safe(row.exit_note), cellClass: "reason-cell" },
  { key: "reason", label: "开仓原因", render: (row) => safe(row.reason), cellClass: "reason-cell" },
];

const recentTradeFields = [
  { key: "opened_at", label: "开仓时间", render: (row) => fmtDateTimeCell(row.opened_at) },
  { key: "settled_at", label: "结算时间", render: (row) => fmtDateTimeCell(row.settled_at) },
  { key: "round_id", label: "市场", render: (row) => marketLinkCell(row), cellClass: "mono-cell" },
  { key: "strategy_type", label: "策略", render: (row) => safe(row.strategy_type) },
  { key: "side", label: "方向", render: (row) => `<span class="${sideClass(row.side)}">${safe(row.side)}</span>` },
  { key: "status", label: "状态", render: (row) => tradeStatusText(row) },
  { key: "stake", label: "本金", render: (row) => fmtMoneyCell(row.stake) },
  { key: "entry_price", label: "买入价", render: (row) => fmtNumberCell(row.entry_price, 4) },
  { key: "entry_probability_pct", label: "买入概率", render: (row) => fmtPctCell(row.entry_probability_pct) },
  { key: "shares", label: "份额", render: (row) => fmtNumberCell(row.shares, 6) },
  { key: "payout", label: "结算回款", render: (row) => fmtMoneyCell(row.payout) },
  { key: "pnl", label: "净盈亏", render: (row) => fmtSignedMoneyCell(row.pnl) },
  { key: "roi_pct", label: "ROI", render: (row) => fmtSignedPctCell(row.roi_pct) },
  { key: "max_payout", label: "最大回款", render: (row) => fmtMoneyCell(row.max_payout) },
  { key: "max_profit", label: "最大盈利", render: (row) => fmtSignedMoneyCell(row.max_profit) },
  { key: "outcome", label: "结果", render: (row) => `<span class="${sideClass(row.outcome)}">${safe(row.outcome)}</span>` },
  { key: "settlement_source_label", label: "结算来源", render: (row) => safe(row.settlement_source_label || row.settlement_source || "-") },
  { key: "target_price", label: "目标价", render: (row) => fmtMoneyCell(row.target_price) },
  { key: "final_price", label: "最终价", render: (row) => fmtMoneyCell(row.final_price) },
  { key: "final_distance_bps", label: "最终距离bps", render: (row) => fmtSignedBpsCell(row.final_distance_bps) },
  { key: "confidence", label: "置信度", render: (row) => fmtPctCell(Number(row.confidence) * 100) },
  { key: "move_bps", label: "开仓距离bps", render: (row) => fmtSignedBpsCell(row.move_bps) },
  { key: "exit_note", label: "退出标记", render: (row) => safe(row.exit_note), cellClass: "reason-cell" },
  { key: "reason", label: "开仓原因", render: (row) => safe(row.reason), cellClass: "reason-cell" },
];

const recentOrderFields = [
  { key: "detail_toggle", label: "明细", render: (row) => orderToggleText(row), cellClass: "mono-cell" },
  { key: "cancel_action", label: "操作", render: (row) => orderCancelButton(row) },
  { key: "created_at", label: "时间", render: (row) => fmtDateTimeCell(row.created_at) },
  { key: "round_id", label: "市场", render: (row) => marketLinkCell(row), cellClass: "mono-cell" },
  { key: "side", label: "方向", render: (row) => `<span class="${sideClass(row.side)}">${safe(row.side)}</span>` },
  { key: "order_type", label: "类型", render: (row) => safe(row.order_type) },
  { key: "status", label: "状态", render: (row) => orderStatusText(row.status) },
  { key: "limit_price", label: "限价", render: (row) => fmtNumberCell(row.limit_price, 4) },
  { key: "requested_cash", label: "预算", render: (row) => fmtMoneyCell(row.requested_cash) },
  { key: "avg_fill_price", label: "均价", render: (row) => fmtNumberCell(row.avg_fill_price, 4) },
  { key: "filled_shares", label: "成交份额", render: (row) => fmtNumberCell(row.filled_shares, 6) },
  { key: "cash_spent", label: "花费", render: (row) => fmtMoneyCell(row.cash_spent) },
  { key: "fee", label: "手续费", render: (row) => fmtMoneyCell(row.fee) },
  { key: "fill_count", label: "成交档", render: (row) => fmtNumberCell(row.fill_count, 0) },
  { key: "trade_id", label: "持仓ID", render: (row) => safe(row.trade_id || "-"), cellClass: "mono-cell" },
  { key: "reason", label: "原因", render: (row) => safe(row.reason), cellClass: "reason-cell" },
];

const marketPaperOrderFields = [
  { key: "created_at", label: "时间", render: (row) => fmtDateTimeCell(row.created_at) },
  { key: "question", label: "市场", render: (row) => marketOrderQuestionCell(row), cellClass: "reason-cell market-question-cell" },
  { key: "side", label: "方向", render: (row) => `<span class="${sideClass(row.side)}">${safe(row.side || "-")}</span>` },
  { key: "status", label: "订单状态", render: (row) => orderStatusText(row.status) },
  { key: "settlement_result", label: "结算结果", render: (row) => marketSettlementBadge(row) },
  { key: "limit_price", label: "限价", render: (row) => fmtNumberCell(row.limit_price, 4), cellClass: "market-num-cell" },
  { key: "avg_fill_price", label: "成交均价", render: (row) => fmtNumberCell(row.avg_fill_price, 4), cellClass: "market-num-cell" },
  { key: "requested_cash", label: "预算", render: (row) => fmtMoneyCell(row.requested_cash), cellClass: "market-num-cell" },
  { key: "cash_spent", label: "实际花费", render: (row) => fmtMoneyCell(row.cash_spent), cellClass: "market-num-cell" },
  { key: "filled_shares", label: "成交份额", render: (row) => fmtNumberCell(row.filled_shares, 4), cellClass: "market-num-cell" },
  { key: "current_bid", label: "当前买一", render: (row) => fmtMarketNumberCell(row, "current_bid", 4), cellClass: "market-num-cell" },
  { key: "current_ask", label: "当前卖一", render: (row) => fmtMarketNumberCell(row, "current_ask", 4), cellClass: "market-num-cell" },
  { key: "exit_value", label: "可退出回款", render: (row) => fmtMarketMoneyCell(row, "exit_value"), cellClass: "market-num-cell" },
  { key: "unrealized_pnl", label: "未实现盈亏", render: (row) => fmtMarketSignedMoneyCell(row, "unrealized_pnl"), cellClass: "market-num-cell" },
  { key: "unrealized_roi_pct", label: "未实现ROI", render: (row) => fmtMarketSignedPctCell(row, "unrealized_roi_pct"), cellClass: "market-num-cell" },
  { key: "max_payout", label: "最大回款", render: (row) => fmtMarketMoneyCell(row, "max_payout"), cellClass: "market-num-cell" },
  { key: "max_profit", label: "最大盈利", render: (row) => fmtMarketSignedMoneyCell(row, "max_profit"), cellClass: "market-num-cell" },
  { key: "max_loss", label: "最大亏损", render: (row) => fmtMarketMoneyCell(row, "max_loss"), cellClass: "market-num-cell" },
  { key: "payout", label: "结算回款", render: (row) => fmtMoneyCell(row.payout), cellClass: "market-num-cell" },
  { key: "net_pnl", label: "净盈亏", render: (row) => fmtSignedMoneyCell(row.net_pnl), cellClass: "market-num-cell" },
  { key: "roi_pct", label: "ROI", render: (row) => fmtSignedPctCell(row.roi_pct), cellClass: "market-num-cell" },
  { key: "fill_count", label: "成交档", render: (row) => fmtNumberCell(row.fill_count, 0), cellClass: "market-num-cell" },
  { key: "fee", label: "手续费", render: (row) => fmtMoneyCell(row.fee), cellClass: "market-num-cell" },
  { key: "settled_at", label: "结算时间", render: (row) => fmtDateTimeCell(row.settled_at) },
  { key: "trade_id", label: "持仓ID", render: (row) => safe(row.trade_id || "-"), cellClass: "mono-cell" },
  { key: "id", label: "订单ID", render: (row) => safe(row.id || "-"), cellClass: "mono-cell" },
  { key: "round_id", label: "市场ID", render: (row) => safe(row.round_id || "-"), cellClass: "mono-cell reason-cell" },
  { key: "reason", label: "原因", render: (row) => safe(row.reason || "-"), cellClass: "reason-cell" },
];

const comboField = {
  key: "combo",
  label: "组合",
  render: (row) => `
    <strong>${safe(row.combo || "主账户")}</strong>
    <span class="subtle mono-cell">${safe(row.variant_id || row.account_scope || "")}</span>
  `,
};

const experimentOpenFields = [comboField, ...openTradeFields];
const experimentRecentFields = [comboField, ...recentTradeFields];
const experimentOrderFields = [
  comboField,
  ...recentOrderFields.filter((field) => !["detail_toggle", "cancel_action"].includes(field.key)),
];
const scopedOrderFields = [comboField, ...recentOrderFields.filter((field) => field.key !== "cancel_action")];
const scopedOpenFields = [comboField, ...openTradeFields];
const scopedRecentFields = [comboField, ...recentTradeFields];

const defaultOpenFieldKeys = [
  "live_sell_action", "position_state", "strategy_type", "side", "stake", "entry_price", "shares", "current_bid", "current_ask",
  "exit_value", "unrealized_pnl", "unrealized_roi_pct", "max_payout",
  "max_profit", "target_price", "current_price", "current_distance_bps",
  "left", "reason",
];

const defaultRecentFieldKeys = [
  "opened_at", "settled_at", "strategy_type", "side", "status", "stake", "entry_price",
  "shares", "payout", "pnl", "roi_pct", "outcome", "target_price",
  "settlement_source_label", "final_price", "final_distance_bps", "exit_note", "reason",
];

const defaultOrderFieldKeys = [
  "detail_toggle", "cancel_action", "created_at", "side", "order_type", "status", "limit_price", "requested_cash",
  "avg_fill_price", "filled_shares", "cash_spent", "fee", "fill_count", "reason",
];

const defaultMarketPaperOrderFieldKeys = [
  "created_at", "question", "side", "status", "settlement_result", "limit_price",
  "avg_fill_price", "cash_spent", "filled_shares", "current_bid", "exit_value",
  "unrealized_pnl", "unrealized_roi_pct", "max_payout", "max_profit", "net_pnl", "roi_pct",
];

function experimentFieldKeys(kind) {
  const base = selectedFields[kind] || [];
  const extra = kind === "open" ? ["live_sell_action"] : [];
  return ["combo", ...extra, ...base.filter((key) => !["detail_toggle", "cancel_action", "live_sell_action"].includes(key))];
}

let selectedFields = {
  open: loadSelectedFields("open", openTradeFields, defaultOpenFieldKeys),
  order: loadSelectedFields("order", recentOrderFields, defaultOrderFieldKeys),
  recent: loadSelectedFields("recent", recentTradeFields, defaultRecentFieldKeys),
  marketPaperOrder: loadSelectedFields("marketPaperOrder", marketPaperOrderFields, defaultMarketPaperOrderFieldKeys),
};

function cls(value) {
  if (value > 0) return "positive";
  if (value < 0) return "negative";
  return "";
}

function signedMoney(value) {
  const parsed = toNumber(value) || 0;
  return `${parsed > 0 ? "+" : ""}${money.format(parsed)}`;
}

function percentText(value) {
  return `${number.format(toNumber(value) || 0)}%`;
}

function liveStopWinFeePerShare(price) {
  const feeRate = toNumber(latestStatus?.settings?.paper_taker_fee_rate) ?? 0.07;
  const clamped = Math.max(0.01, Math.min(0.99, toNumber(price) ?? 0));
  return feeRate * clamped * (1 - clamped);
}

function liveStopWinExitNet(shares, price) {
  const normalizedShares = Math.max(0, toNumber(shares) ?? 0);
  const clampedPrice = Math.max(0.01, Math.min(0.99, toNumber(price) ?? 0));
  return normalizedShares * clampedPrice - normalizedShares * liveStopWinFeePerShare(clampedPrice);
}

function liveStopWinTriggerPrice(stake, shares, targetPnl) {
  const normalizedStake = Math.max(0, toNumber(stake) ?? 0);
  const normalizedShares = Math.max(0, toNumber(shares) ?? 0);
  const requiredCash = normalizedStake + Math.max(0, toNumber(targetPnl) ?? 0);
  if (!normalizedShares || !requiredCash) return null;
  if (liveStopWinExitNet(normalizedShares, 0.99) + 0.000001 < requiredCash) return null;
  let low = 0.01;
  let high = 0.99;
  for (let i = 0; i < 40; i += 1) {
    const mid = (low + high) / 2;
    if (liveStopWinExitNet(normalizedShares, mid) + 0.000001 >= requiredCash) {
      high = mid;
    } else {
      low = mid;
    }
  }
  return Math.max(0.01, Math.min(0.99, Math.ceil(high * 10000 - 0.000001) / 10000));
}

function liveStopWinEstimate(settings = {}) {
  const pct = Math.max(0, Math.min(100, toNumber(ids.livePaperStopWinTakeProfitPct?.value) ?? toNumber(settings.paper_stop_win_take_profit_pct) ?? 8));
  const stake = Math.max(0.1, toNumber(ids.liveStakeDollars?.value) ?? toNumber(settings.stake_dollars) ?? 2);
  const liveSignalEntry = toNumber(latestStatus?.runtime?.live_trading?.last_signal?.entry_price);
  const maxEntry = toNumber(ids.liveMaxEntryPrice?.value) ?? toNumber(settings.max_entry_price) ?? 0.5;
  const entry = Math.max(0.01, Math.min(0.99, liveSignalEntry && liveSignalEntry > 0 ? liveSignalEntry : maxEntry));
  if (pct >= 100) {
    return { disabled: true, pct, stake, entry };
  }
  const entryCashPerShare = entry + liveStopWinFeePerShare(entry);
  const shares = entryCashPerShare > 0 ? stake / entryCashPerShare : 0;
  const maxProfit = Math.max(0, shares - stake);
  const targetPnl = maxProfit * pct / 100;
  const exitPrice = liveStopWinTriggerPrice(stake, shares, targetPnl);
  if (!exitPrice) {
    return { disabled: false, unreachable: true, pct, stake, entry, shares, maxProfit, targetPnl };
  }
  const grossExit = shares * exitPrice;
  const exitFee = shares * liveStopWinFeePerShare(exitPrice);
  const estimatedPnl = grossExit - exitFee - stake;
  const estimatedRoi = stake > 0 ? (estimatedPnl / stake) * 100 : 0;
  return { disabled: false, pct, stake, entry, exitPrice, shares, maxProfit, targetPnl, grossExit, exitFee, estimatedPnl, estimatedRoi };
}

function renderLiveStopWinEstimate(settings = {}) {
  if (!ids.livePaperStopWinEstimate) return;
  const estimate = liveStopWinEstimate(settings);
  ids.livePaperStopWinEstimate.classList.toggle("is-disabled", estimate.disabled);
  if (estimate.disabled) {
    ids.livePaperStopWinEstimate.innerHTML = `
      <span>状态<strong>关闭止盈</strong></span>
      <span>配置<strong>${fmtNumberCell(estimate.pct, 1)}%</strong></span>
      <span>说明<strong>只终局结算</strong></span>
    `;
    return;
  }
  if (estimate.unreachable) {
    ids.livePaperStopWinEstimate.innerHTML = `
      <span>最大盈利<strong>${signedMoney(estimate.maxProfit)}</strong></span>
      <span>目标盈利<strong>${signedMoney(estimate.targetPnl)}</strong></span>
      <span>状态<strong>接近终局价才可能触发</strong></span>
    `;
    return;
  }
  ids.livePaperStopWinEstimate.innerHTML = `
    <span>估算入场<strong>${fmtNumberCell(estimate.entry, 4)}</strong></span>
    <span>最大盈利<strong>${signedMoney(estimate.maxProfit)}</strong></span>
    <span>目标盈利<strong>${signedMoney(estimate.targetPnl)}</strong></span>
    <span>触发卖一<strong>${fmtNumberCell(estimate.exitPrice, 4)}</strong></span>
  `;
}

function fmtTime(seconds) {
  if (!seconds) return "-";
  return new Date(seconds * 1000).toLocaleTimeString("zh-CN", { hour12: false });
}

function fmtMs(ms) {
  if (!ms) return "-";
  return new Date(ms).toLocaleTimeString("zh-CN", { hour12: false });
}

function setLiveSettingsOpen(open) {
  liveSettingsOpen = Boolean(open);
  if (ids.liveSettingsPanel) ids.liveSettingsPanel.hidden = !liveSettingsOpen;
  if (ids.liveSettingsToggle) ids.liveSettingsToggle.setAttribute("aria-expanded", liveSettingsOpen ? "true" : "false");
}

function toggleLiveSettingsPanel() {
  setLiveSettingsOpen(!liveSettingsOpen);
}

function liveSettingsFieldKey(input) {
  return input?.id || input?.name || (input?.dataset?.liveFallbackSource ? `live-fallback-${input.dataset.liveFallbackSource}` : "");
}

function syncLiveSaveDirtyState() {
  if (!ids.liveSaveSettings) return;
  const dirty = liveSettingsDirtyFields.size > 0;
  ids.liveSaveSettings.classList.toggle("is-dirty", dirty);
  ids.liveSaveSettings.title = dirty ? "有未保存的实盘配置" : "";
}

function markLiveSettingsDirty(input) {
  const key = liveSettingsFieldKey(input);
  if (!key) return;
  const serverValue = input.dataset.serverValue;
  const currentValue = input.type === "checkbox" ? String(Boolean(input.checked)) : String(input.value ?? "");
  if (serverValue !== undefined && currentValue === serverValue) {
    liveSettingsDirtyFields.delete(key);
  } else {
    liveSettingsDirtyFields.add(key);
  }
  syncLiveSaveDirtyState();
}

function clearLiveSettingsDirty(keys = null) {
  if (Array.isArray(keys)) {
    for (const key of keys) liveSettingsDirtyFields.delete(key);
  } else {
    liveSettingsDirtyFields.clear();
  }
  syncLiveSaveDirtyState();
}

function normalizeLiveRealStrategyId(value) {
  const text = String(value || "").trim().toUpperCase();
  return text || LIVE_REAL_DEFAULT_STRATEGY_ID;
}

function liveStrategyOptions(settings = {}, live = {}) {
  const raw = Array.isArray(settings.live_strategy_options)
    ? settings.live_strategy_options
    : Array.isArray(live.live_strategy_options)
      ? live.live_strategy_options
      : [];
  const fallback = [
    { variant_id: LIVE_REAL_DEFAULT_STRATEGY_ID, combo: "SINGLE + FAK REAL" },
    { variant_id: LIVE_REAL_STOP_WIN_STRATEGY_ID, combo: "SINGLE + FAK REAL STOP WIN" },
    { variant_id: LIVE_REAL_AGGRESSIVE_EDGE_STRATEGY_ID, combo: "SINGLE + FAK Aggressive Edge REAL" },
    { variant_id: LIVE_REAL_AGGRESSIVE_EDGE_V10_STRATEGY_ID, combo: "SINGLE + FAK Aggressive Edge V10 REAL" },
    { variant_id: LIVE_REAL_AGGRESSIVE_EDGE_V11_STRATEGY_ID, combo: "SINGLE + FAK Aggressive Edge V11 REAL" },
    { variant_id: LIVE_REAL_AGGRESSIVE_EDGE_V11_1_STRATEGY_ID, combo: "SINGLE + FAK Aggressive Edge V11.1 REAL" },
    { variant_id: LIVE_REAL_AGGRESSIVE_EDGE_V11_DOWN_ONLY_STRATEGY_ID, combo: "SINGLE + FAK Aggressive Edge V11 Down-only REAL" },
    { variant_id: LIVE_REAL_AGGRESSIVE_EDGE_V11_DOWN_ONLY_ACTIVE_STRATEGY_ID, combo: "SINGLE + FAK Aggressive Edge V11 Down-only Active REAL" },
    { variant_id: LIVE_REAL_AGGRESSIVE_EDGE_V12_STRATEGY_ID, combo: "SINGLE + FAK Aggressive Edge V12 REAL" },
  ];
  const rows = raw.length ? raw : fallback;
  const seen = new Set();
  return rows.map((row) => {
    const value = normalizeLiveRealStrategyId(row?.variant_id);
    const readiness = row?.sample_readiness || {};
    const settled = toNumber(readiness?.settled_count);
    const readinessLabel = readiness?.label
      ? `${readiness.label}${settled == null ? "" : ` ${fmtNumberCell(settled, 0)}/80`}`
      : "";
    const readinessStrategyIds = new Set([
      LIVE_REAL_AGGRESSIVE_EDGE_V10_STRATEGY_ID,
      LIVE_REAL_AGGRESSIVE_EDGE_V11_STRATEGY_ID,
      LIVE_REAL_AGGRESSIVE_EDGE_V11_1_STRATEGY_ID,
      LIVE_REAL_AGGRESSIVE_EDGE_V11_DOWN_ONLY_STRATEGY_ID,
      LIVE_REAL_AGGRESSIVE_EDGE_V11_DOWN_ONLY_ACTIVE_STRATEGY_ID,
      LIVE_REAL_AGGRESSIVE_EDGE_V12_STRATEGY_ID,
    ]);
    const label = readinessStrategyIds.has(value) && readinessLabel
      ? `${String(row?.combo || value)} · ${readinessLabel}`
      : String(row?.combo || value);
    return {
      value,
      label,
    };
  }).filter((row) => {
    if (seen.has(row.value)) return false;
    seen.add(row.value);
    return true;
  });
}

function liveStrategyTableOptions(data = latestStatus) {
  const settings = data?.settings?.live_trading || {};
  const live = data?.runtime?.live_trading || {};
  const hasLiveConfig = Boolean(
    live?.variant ||
      live?.live_strategy_options ||
      settings?.live_strategy_options ||
      settings?.live_strategy_id
  );
  if (!hasLiveConfig) return [];
  return liveStrategyOptions(settings, live).map((row) => ({
    value: `live:${row.value}`,
    label: row.label,
  }));
}

function liveStrategyLabel(data = latestStatus, variantId = null) {
  const normalized = normalizeLiveRealStrategyId(variantId);
  const option = liveStrategyTableOptions(data).find((row) => {
    const parsed = parseAccountScope(row.value);
    return parsed.scope === "live" && parsed.variantId === normalized;
  });
  return option?.label || normalized || LIVE_REAL_DEFAULT_STRATEGY_ID;
}

function currentLiveStrategyId(settings = {}, live = {}) {
  return normalizeLiveRealStrategyId(settings.live_strategy_id || live.live_strategy_id || live.variant_id);
}

function setLiveStrategyIfIdle(settings = {}, live = {}, { preserveDirty = false } = {}) {
  const select = ids.liveStrategyId;
  if (!select) return;
  const options = liveStrategyOptions(settings, live);
  const optionsKey = options.map((option) => `${option.value}:${option.label}`).join("|");
  if (select.dataset.optionsKey !== optionsKey) {
    select.replaceChildren(...options.map((option) => {
      const node = document.createElement("option");
      node.value = option.value;
      node.textContent = option.label;
      return node;
    }));
    select.dataset.optionsKey = optionsKey;
  }
  const selected = currentLiveStrategyId(settings, live);
  const nextValue = options.some((option) => option.value === selected) ? selected : LIVE_REAL_DEFAULT_STRATEGY_ID;
  select.dataset.serverValue = nextValue;
  const key = liveSettingsFieldKey(select);
  if (preserveDirty && key && liveSettingsDirtyFields.has(key)) return;
  if (document.activeElement === select) return;
  select.value = nextValue;
  if (key) liveSettingsDirtyFields.delete(key);
  syncLiveSaveDirtyState();
}

function updateLiveStrategyUi(settings = {}, live = {}) {
  const strategyId = normalizeLiveRealStrategyId(ids.liveStrategyId?.value || currentLiveStrategyId(settings, live));
  const enabled = Boolean(settings.enabled ?? live.enabled);
  if (ids.liveStrategyId) {
    ids.liveStrategyId.disabled = enabled;
    ids.liveStrategyId.title = enabled ? "实盘开启中禁止切换策略，请先关闭实盘" : "";
  }
  if (ids.liveStopWinSettings) {
    ids.liveStopWinSettings.classList.toggle("is-hidden", strategyId !== LIVE_REAL_STOP_WIN_STRATEGY_ID);
  }
}

function liveSettingsFormControls() {
  return [
    ids.liveStrategyId,
    ids.liveInitialBalance,
    ids.liveStakeDollars,
    ids.liveMaxOpenTrades,
    ids.liveMaxEntryPrice,
    ids.liveMaxDailyLoss,
    ids.liveMaxTotalDrawdown,
    ids.liveRetryCount,
    ids.liveRetryDelayMs,
    ids.livePaperStopWinTakeProfitPct,
    ids.liveComplianceAck,
    ...(ids.liveFallbackSources || []),
  ].filter(Boolean);
}

function bindLiveSettingsDirtyTracking() {
  for (const input of liveSettingsFormControls()) {
    input.addEventListener("input", () => markLiveSettingsDirty(input));
    input.addEventListener("change", () => markLiveSettingsDirty(input));
  }
}

function bindLiveStopWinEstimate() {
  for (const input of [ids.livePaperStopWinTakeProfitPct, ids.liveStakeDollars, ids.liveMaxEntryPrice].filter(Boolean)) {
    input.addEventListener("input", () => renderLiveStopWinEstimate(latestStatus?.settings?.live_trading || {}));
    input.addEventListener("change", () => renderLiveStopWinEstimate(latestStatus?.settings?.live_trading || {}));
  }
}

function applyBtcRuntimeState(data = latestStatus) {
  const runtime = data?.runtime?.btc_runtime || {};
  const paused = Boolean(runtime.paused);
  const changed = paused !== btcRuntimePaused;
  btcRuntimePaused = paused;
  renderBtcRuntimeState(runtime);
  if (paused) {
    closeBtcSockets();
    return;
  }
  if (changed && pageVisible) {
    connectPriceSocket();
    connectOkxSocket();
    connectBinanceMarketSocket();
    if (activeMarket?.up_token && activeMarket?.down_token) connectMarketSocket();
    postSnapshotSoon(true);
  }
}

function renderBtcRuntimeState(runtime = {}) {
  const paused = Boolean(runtime.paused);
  if (ids.btcRuntimeToggle) {
    ids.btcRuntimeToggle.textContent = paused ? "恢复 BTC" : "暂停 BTC";
    ids.btcRuntimeToggle.setAttribute("aria-pressed", paused ? "true" : "false");
    ids.btcRuntimeToggle.classList.toggle("is-paused", paused);
    ids.btcRuntimeToggle.disabled = btcRuntimeSaving;
  }
  if (ids.btcRuntimeStatus) {
    ids.btcRuntimeStatus.textContent = paused ? "BTC 已暂停" : "BTC 采集中";
    ids.btcRuntimeStatus.classList.toggle("is-paused", paused);
    ids.btcRuntimeStatus.title = runtime.message || "";
  }
}

function setMarketConfigOpen(open) {
  marketConfigOpen = Boolean(open);
  if (ids.marketConfigPanel) ids.marketConfigPanel.hidden = !marketConfigOpen;
  if (ids.marketConfigToggle) ids.marketConfigToggle.setAttribute("aria-expanded", marketConfigOpen ? "true" : "false");
}

function toggleMarketConfigPanel() {
  setMarketConfigOpen(!marketConfigOpen);
}

function mergeBtcRuntimeIntoLatestStatus(runtime = {}) {
  const status = latestStatus && typeof latestStatus === "object" ? latestStatus : {};
  const statusRuntime = status.runtime && typeof status.runtime === "object" ? status.runtime : {};
  latestStatus = {
    ...status,
    runtime: {
      ...statusRuntime,
      btc_runtime: runtime,
    },
  };
}

async function toggleBtcRuntimePaused() {
  if (btcRuntimeSaving) return;
  btcRuntimeSaving = true;
  renderBtcRuntimeState(latestStatus?.runtime?.btc_runtime || { paused: btcRuntimePaused });
  try {
    const res = await fetch("/api/btc-runtime", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ paused: !btcRuntimePaused }),
    });
    if (!res.ok) throw new Error(`btc runtime HTTP ${res.status}`);
    const payload = await res.json();
    if (payload.snapshot) {
      applyStatusPayload(payload.snapshot, { refreshAuxiliary: false });
    } else {
      const runtime = payload.btc_runtime || {};
      mergeBtcRuntimeIntoLatestStatus(runtime);
      applyBtcRuntimeState(latestStatus);
    }
  } finally {
    btcRuntimeSaving = false;
    renderBtcRuntimeState(latestStatus?.runtime?.btc_runtime || { paused: btcRuntimePaused });
  }
}

function closeBtcSockets() {
  releaseSnapshotLeadership();
  const sockets = [marketSocket, priceSocket, okxSocket, binanceMarketSocket].filter(Boolean);
  marketSocket = null;
  priceSocket = null;
  okxSocket = null;
  binanceMarketSocket = null;
  if (marketPing) clearInterval(marketPing);
  if (pricePing) clearInterval(pricePing);
  if (okxPing) clearInterval(okxPing);
  marketPing = null;
  pricePing = null;
  okxPing = null;
  for (const socket of sockets) {
    try {
      socket.close();
    } catch (_) {
      continue;
    }
  }
  marketWsStatus = "paused";
  priceWsStatus = "paused";
  okxWsStatus = "paused";
  binanceMarketWsStatus = "paused";
}

function appendLiveLog({ key = "", level = "info", title = "", message = "", details = [], code = "", at_ms = null } = {}) {
  if (!ids.liveTerminalLines) return;
  const normalizedDetails = Array.isArray(details) ? details.filter(Boolean).map((item) => String(item)) : [];
  const normalized = {
    level: String(level || "info"),
    title: String(title || "实盘日志"),
    message: String(message || ""),
    details: normalizedDetails,
    code: String(code || ""),
  };
  const signature = JSON.stringify(normalized);
  if (key) {
    const previous = liveLogLastByKey.get(key);
    if (previous === signature) return;
      liveLogLastByKey.set(key, signature);
  }
  const logAtMs = at_ms === null || at_ms === undefined ? Date.now() : normalizeMs(at_ms);
  liveLogRows.unshift({ ...normalized, at_ms: logAtMs });
  liveLogRows = liveLogRows
    .sort((left, right) => (toNumber(right.at_ms) || 0) - (toNumber(left.at_ms) || 0))
    .slice(0, LIVE_LOG_LIMIT);
  renderLiveTerminal();
}

function renderLiveTerminal() {
  if (!ids.liveTerminalLines) return;
  if (isLiveCopyInteractionActive("terminal")) {
    pendingLiveTerminalRender = true;
    scheduleProtectedLiveCopyFlush();
    return;
  }
  pendingLiveTerminalRender = false;
  if (!liveLogRows.length) {
    ids.liveTerminalLines.innerHTML = `<div class="live-terminal-empty">等待实盘事件</div>`;
    return;
  }
  ids.liveTerminalLines.innerHTML = liveLogRows.map((row) => {
    const details = row.details.length
      ? `<div class="live-log-details">${row.details.map((item) => `<div>${safe(item)}</div>`).join("")}</div>`
      : "";
    const code = row.code ? `<pre class="live-log-code">${safe(row.code)}</pre>` : "";
    return `<div class="live-log-entry ${safe(row.level)}">` +
      `<div class="live-log-main">` +
        `<span class="live-log-time">${safe(fmtMs(row.at_ms))}</span>` +
        `<span class="live-log-title">${safe(row.title)}</span>` +
        `${row.message ? `<span class="live-log-message">${safe(row.message)}</span>` : ""}` +
      `</div>${details}${code}</div>`;
  }).join("");
}

function normalizeMarketLlmLog(row = {}) {
  const seq = Number(row.seq) || 0;
  const level = String(row.level || "info").toLowerCase();
  const safeLevel = ["info", "pass", "warn", "error"].includes(level) ? level : "info";
  const details = Array.isArray(row.details) ? row.details.filter(Boolean).map((item) => String(item)) : [];
  const moduleName = String(row.module || "market").trim();
  const title = String(row.title || "市场日志");
  return {
    seq,
    at_ms: normalizeMs(row.at_ms || row.at || Date.now()),
    level: safeLevel,
    module: moduleName,
    event_type: String(row.event_type || "log"),
    title: moduleName ? `${moduleName} · ${title}` : title,
    message: String(row.message || ""),
    details,
    code: String(row.code || ""),
  };
}

function renderMarketLlmTerminal() {
  if (!ids.marketLlmTerminalLines) return;
  if (isLiveCopyInteractionActive("market-terminal")) {
    pendingMarketTerminalRender = true;
    scheduleProtectedLiveCopyFlush();
    return;
  }
  pendingMarketTerminalRender = false;
  if (!marketLlmLogRows.length) {
    ids.marketLlmTerminalLines.innerHTML = `<div class="live-terminal-empty">等待市场日志</div>`;
    return;
  }
  ids.marketLlmTerminalLines.innerHTML = marketLlmLogRows.map((row) => {
    const details = row.details.length
      ? `<div class="live-log-details">${row.details.map((item) => `<div>${safe(item)}</div>`).join("")}</div>`
      : "";
    const code = row.code ? `<pre class="live-log-code">${safe(row.code)}</pre>` : "";
    return `<div class="live-log-entry ${safe(row.level)}">` +
      `<div class="live-log-main">` +
        `<span class="live-log-time">${safe(fmtMs(row.at_ms))}</span>` +
        `<span class="live-log-title">${safe(row.title)}</span>` +
        `${row.message ? `<span class="live-log-message">${safe(row.message)}</span>` : ""}` +
      `</div>${details}${code}</div>`;
  }).join("");
}

function applyMarketLlmTerminalPayload(payload = {}) {
  const logs = Array.isArray(payload.logs) ? payload.logs.map(normalizeMarketLlmLog) : [];
  const existingSeq = new Set(marketLlmLogRows.map((row) => row.seq).filter(Boolean));
  for (const row of logs) {
    if (row.seq && existingSeq.has(row.seq)) continue;
    marketLlmLogRows.push(row);
    if (row.seq) existingSeq.add(row.seq);
  }
  const payloadLatestSeq = Number(payload.latest_seq) || 0;
  marketLlmLatestSeq = Math.max(marketLlmLatestSeq, payloadLatestSeq, ...logs.map((row) => row.seq || 0));
  marketLlmTerminalStatus = payload.status && typeof payload.status === "object" ? payload.status : {};
  marketLlmLogRows = marketLlmLogRows
    .sort((left, right) => (toNumber(right.at_ms) || 0) - (toNumber(left.at_ms) || 0))
    .slice(0, MARKET_LLM_LOG_LIMIT);
  if (ids.marketLlmTerminalMeta) {
    const state = String(marketLlmTerminalStatus.message || "等待日志");
    const updatedAt = payload.updated_at ? fmtMs(normalizeMs(payload.updated_at)) : "-";
    ids.marketLlmTerminalMeta.textContent = `${state} · ${updatedAt} · #${marketLlmLatestSeq}`;
  }
  renderMarketLlmTerminal();
}

async function loadMarketLlmTerminal(force = false) {
  if (!ids.marketLlmTerminalLines || marketLlmTerminalLoading) return;
  if (!force && !marketPageActive()) return;
  marketLlmTerminalLoading = true;
  try {
    const params = new URLSearchParams({
      limit: String(MARKET_LLM_LOG_LIMIT),
      after_seq: String(marketLlmLatestSeq),
    });
    const res = await fetch(`/api/market-llm-terminal?${params.toString()}`);
    if (!res.ok) throw new Error(`market terminal HTTP ${res.status}`);
    applyMarketLlmTerminalPayload(await res.json());
  } finally {
    marketLlmTerminalLoading = false;
  }
}

function marketSettingElements() {
  return {
    scanner_enabled: ids.marketScannerToggle,
    llm_enabled: ids.marketLlmToggle,
    llm_model: ids.marketLlmModel,
    evidence_enabled: ids.marketEvidenceToggle,
    paper_auto_enabled: ids.marketPaperAutoToggle,
    paper_probe_enabled: ids.marketPaperProbeToggle,
    paper_initial_balance: ids.marketInitialBalance,
    paper_stake_dollars: ids.marketStakeDollars,
    paper_max_open_positions: ids.marketMaxOpenPositions,
    paper_probe_max_open_positions: ids.marketProbeMaxOpenPositions,
    paper_probe_min_confidence: ids.marketProbeMinConfidence,
    paper_probe_min_selection_score: ids.marketProbeMinSelectionScore,
    paper_max_daily_loss: ids.marketMaxDailyLoss,
    min_confidence: ids.marketMinConfidence,
    max_entry_price: ids.marketMaxEntryPrice,
    max_spread: ids.marketMaxSpread,
    scan_interval_seconds: ids.marketScanInterval,
    analyze_top_n: ids.marketAnalyzeTopN,
    evidence_max_markets: ids.marketEvidenceMaxMarkets,
    evidence_results_per_market: ids.marketEvidenceResultsPerMarket,
    evidence_timeout_seconds: ids.marketEvidenceTimeout,
    evidence_ttl_seconds: ids.marketEvidenceTtl,
  };
}

function markMarketSettingDirty(event) {
  const entry = Object.entries(marketSettingElements()).find(([, element]) => element === event.currentTarget);
  if (entry) marketSettingsDirtyFields.add(entry[0]);
}

function setMarketInputValue(key, value) {
  const element = marketSettingElements()[key];
  if (!element || marketSettingsDirtyFields.has(key)) return;
  if (element.type === "checkbox") {
    element.checked = Boolean(value);
    return;
  }
  if (value == null) return;
  element.value = String(value);
}

function applyMarketSettingsToControls(settings = {}) {
  setMarketInputValue("scanner_enabled", settings.scanner_enabled);
  setMarketInputValue("llm_enabled", settings.llm_enabled);
  setMarketInputValue("llm_model", settings.llm_model);
  setMarketInputValue("evidence_enabled", settings.evidence_enabled);
  setMarketInputValue("paper_auto_enabled", settings.paper_auto_enabled);
  setMarketInputValue("paper_probe_enabled", settings.paper_probe_enabled);
  setMarketInputValue("paper_initial_balance", settings.paper_initial_balance);
  setMarketInputValue("paper_stake_dollars", settings.paper_stake_dollars);
  setMarketInputValue("paper_max_open_positions", settings.paper_max_open_positions);
  setMarketInputValue("paper_probe_max_open_positions", settings.paper_probe_max_open_positions);
  setMarketInputValue("paper_probe_min_confidence", settings.paper_probe_min_confidence);
  setMarketInputValue("paper_probe_min_selection_score", settings.paper_probe_min_selection_score);
  setMarketInputValue("paper_max_daily_loss", settings.paper_max_daily_loss);
  setMarketInputValue("min_confidence", settings.min_confidence);
  setMarketInputValue("max_entry_price", settings.max_entry_price);
  setMarketInputValue("max_spread", settings.max_spread);
  setMarketInputValue("scan_interval_seconds", settings.scan_interval_seconds);
  setMarketInputValue("analyze_top_n", settings.analyze_top_n);
  setMarketInputValue("evidence_max_markets", settings.evidence_max_markets);
  setMarketInputValue("evidence_results_per_market", settings.evidence_results_per_market);
  setMarketInputValue("evidence_timeout_seconds", settings.evidence_timeout_seconds);
  setMarketInputValue("evidence_ttl_seconds", settings.evidence_ttl_seconds);
  if (ids.marketLiveAutoToggle) {
    ids.marketLiveAutoToggle.checked = false;
    ids.marketLiveAutoToggle.disabled = true;
  }
  marketSettingsLoaded = true;
}

function readMarketNumber(element, fallback = 0) {
  const parsed = Number(element?.value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function marketSettingsPayloadFromControls() {
  return {
    scanner_enabled: Boolean(ids.marketScannerToggle?.checked),
    llm_enabled: Boolean(ids.marketLlmToggle?.checked),
    llm_model: String(ids.marketLlmModel?.value || "").trim(),
    evidence_enabled: Boolean(ids.marketEvidenceToggle?.checked),
    paper_auto_enabled: Boolean(ids.marketPaperAutoToggle?.checked),
    paper_probe_enabled: Boolean(ids.marketPaperProbeToggle?.checked),
    live_auto_enabled: false,
    paper_initial_balance: readMarketNumber(ids.marketInitialBalance, 100),
    paper_stake_dollars: readMarketNumber(ids.marketStakeDollars, 2),
    paper_max_open_positions: Math.round(readMarketNumber(ids.marketMaxOpenPositions, 3)),
    paper_probe_max_open_positions: Math.round(readMarketNumber(ids.marketProbeMaxOpenPositions, 1)),
    paper_probe_min_confidence: readMarketNumber(ids.marketProbeMinConfidence, 0.55),
    paper_probe_min_selection_score: readMarketNumber(ids.marketProbeMinSelectionScore, 14),
    paper_max_daily_loss: readMarketNumber(ids.marketMaxDailyLoss, 10),
    min_confidence: readMarketNumber(ids.marketMinConfidence, 0.72),
    max_entry_price: readMarketNumber(ids.marketMaxEntryPrice, 0.65),
    max_spread: readMarketNumber(ids.marketMaxSpread, 0.04),
    scan_interval_seconds: readMarketNumber(ids.marketScanInterval, 30),
    analyze_top_n: Math.round(readMarketNumber(ids.marketAnalyzeTopN, 10)),
    evidence_max_markets: Math.round(readMarketNumber(ids.marketEvidenceMaxMarkets, 6)),
    evidence_results_per_market: Math.round(readMarketNumber(ids.marketEvidenceResultsPerMarket, 4)),
    evidence_timeout_seconds: readMarketNumber(ids.marketEvidenceTimeout, 6),
    evidence_ttl_seconds: readMarketNumber(ids.marketEvidenceTtl, 900),
  };
}

async function loadMarketScoutState(force = false, options = {}) {
  if (!ids.marketPage || marketScoutStateLoading) return;
  if (!force && !marketPageActive()) return;
  marketScoutStateLoading = true;
  const quoteRefresh = Boolean(options.quoteRefresh);
  if (quoteRefresh && ids.marketPaperOrdersRefresh) {
    ids.marketPaperOrdersRefresh.disabled = true;
    ids.marketPaperOrdersRefresh.textContent = "刷新中";
  }
  try {
    const params = new URLSearchParams({ order_limit: "30", order_offset: "0" });
    if (quoteRefresh) params.set("quote_refresh", "1");
    const res = await fetch(`/api/market-scout-state?${params.toString()}`);
    if (!res.ok) throw new Error(`market scout HTTP ${res.status}`);
    applyMarketScoutStatePayload(await res.json());
  } finally {
    marketScoutStateLoading = false;
    if (quoteRefresh && ids.marketPaperOrdersRefresh) {
      ids.marketPaperOrdersRefresh.disabled = false;
      ids.marketPaperOrdersRefresh.textContent = "刷新";
    }
  }
}

async function refreshMarketPaperOrders() {
  await loadMarketScoutState(true, { quoteRefresh: true });
}

async function saveMarketScoutSettings() {
  const payload = marketSettingsPayloadFromControls();
  const task = async () => {
    const res = await fetch("/api/market-scout-settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) throw new Error(`market settings HTTP ${res.status}`);
    marketSettingsDirtyFields.clear();
    applyMarketScoutStatePayload(await res.json());
    setMarketConfigOpen(false);
  };
  return withButtonLoading(ids.marketSaveSettings, task);
}

function applyMarketScoutStatePayload(payload = {}) {
  marketScoutState = payload;
  const settings = payload.settings && typeof payload.settings === "object" ? payload.settings : {};
  applyMarketSettingsToControls(settings);
  renderMarketScoutState();
}

function renderMarketScoutState() {
  if (!ids.marketPage) return;
  const payload = marketScoutState || {};
  const status = payload.status && typeof payload.status === "object" ? payload.status : {};
  const settings = payload.settings && typeof payload.settings === "object" ? payload.settings : {};
  const account = payload.paper_account && typeof payload.paper_account === "object" ? payload.paper_account : {};
  if (ids.marketScoutMeta) {
    const updated = payload.updated_at ? fmtMs(normalizeMs(payload.updated_at)) : "-";
    ids.marketScoutMeta.textContent = `${status.message || "等待扫描器"} · ${updated}`;
  }
  if (ids.marketScoutSummary) {
    ids.marketScoutSummary.innerHTML = [
      marketSummaryPill("扫描", status.scanner_running ? "运行中" : (settings.scanner_enabled ? "开启" : "关闭")),
      marketSummaryPill("LLM", status.llm_enabled ? "开启" : "关闭"),
      marketSummaryPill("证据", settings.evidence_enabled ? (status.evidence?.ok_count ? `${fmtNumberCell(status.evidence.ok_count, 0)}命中` : "开启") : "关闭"),
      marketSummaryPill("探针", settings.paper_probe_enabled ? "开启" : "关闭"),
      marketSummaryPill("候选", fmtNumberCell(status.candidate_count, 0)),
      marketSummaryPill("展示", fmtNumberCell(status.display_candidate_count, 0)),
      marketSummaryPill("LLM候选", fmtNumberCell(status.llm_candidate_count, 0)),
    ].join("");
  }
  const candidates = status.top_candidates || [];
  selectedMarketCandidate(candidates, status.last_decision || null);
  renderMarketPaperAccount(account);
  renderMarketCandidates(candidates, status);
  renderMarketRecommendation(status.last_decision || null, status.last_auto_order || null);
  renderMarketPaperOrders(payload.paper_orders || [], payload.paper_orders_meta || {});
  renderMarketLiveOrders(payload.live || {});
}

function selectedMarketCandidate(candidates, decision = null) {
  if (!Array.isArray(candidates) || !candidates.length) {
    marketSelectedCandidateSlug = "";
    return null;
  }
  const bySlug = new Map(candidates.map((candidate) => [String(candidate.slug || ""), candidate]));
  if (marketSelectedCandidateSlug && bySlug.has(marketSelectedCandidateSlug)) {
    return bySlug.get(marketSelectedCandidateSlug);
  }
  marketSelectedCandidateSlug = "";
  return null;
}

function marketSummaryPill(label, value) {
  return `<span><b>${safe(label)}</b>${safe(String(value ?? "-"))}</span>`;
}

function renderMarketPaperAccount(account = {}) {
  if (!ids.marketPaperAccount) return;
  if (!marketScoutState) {
    ids.marketPaperAccount.innerHTML = `<div class="market-scout-empty">等待账户数据</div>`;
    return;
  }
  const rows = [
    ["总权益", fmtMoneyCell(account.total_equity)],
    ["可用资金", fmtMoneyCell(account.cash_balance)],
    ["持仓风险", fmtMoneyCell(account.open_risk)],
    ["总盈亏", fmtSignedMoneyCell(account.total_pnl)],
    ["胜率", fmtPctCell(account.win_rate)],
    ["开仓", fmtNumberCell(account.open_trades, 0)],
  ];
  ids.marketPaperAccount.innerHTML = rows.map(([label, value]) => `
    <div class="market-account-metric">
      <span>${safe(label)}</span>
      <strong>${value}</strong>
    </div>
  `).join("");
}

function renderMarketCandidates(candidates, status = {}) {
  if (!ids.marketCandidates) return;
  const nextSignature = marketCandidateRenderSignature(candidates, status);
  const nextMarketSignature = marketCandidateListSignature(candidates);
  const existingList = ids.marketCandidates.querySelector(".market-candidate-list");
  if (existingList) marketCandidateScrollTop = existingList.scrollTop;
  if (nextSignature && nextSignature === marketCandidateLastRenderSignature) return;
  const shouldRestoreScroll = Boolean(nextMarketSignature && nextMarketSignature === marketCandidateMarketSignature);
  const body = candidates.length
    ? `<div class="market-candidate-list">${candidates.map((candidate, index) => marketCandidateCard(candidate, index, status)).join("")}</div>`
    : `<div class="market-scout-empty">暂无候选</div>`;
  ids.marketCandidates.innerHTML = `<strong>候选市场</strong>${body}`;
  const nextList = ids.marketCandidates.querySelector(".market-candidate-list");
  if (nextList && shouldRestoreScroll) {
    nextList.scrollTop = marketCandidateScrollTop;
    requestAnimationFrame(() => {
      nextList.scrollTop = marketCandidateScrollTop;
    });
  } else if (!shouldRestoreScroll) {
    marketCandidateScrollTop = 0;
  }
  marketCandidateLastRenderSignature = nextSignature;
  marketCandidateMarketSignature = nextMarketSignature;
}

function marketCandidateRenderSignature(candidates, status = {}) {
  const isAnalyzing = status.state === "analyzing";
  const decision = status.last_decision && typeof status.last_decision === "object" ? status.last_decision : {};
  const autoOrder = status.last_auto_order && typeof status.last_auto_order === "object" ? status.last_auto_order : {};
  if (!Array.isArray(candidates) || !candidates.length) return `empty:${isAnalyzing ? "1" : "0"}`;
  return JSON.stringify({
    analyzing: Boolean(isAnalyzing),
    selected: marketSelectedCandidateSlug,
    decision: [
      decision.decision,
      decision.selected_slug,
      decision.outcome,
      decision.confidence,
      decision.max_entry_price,
      decision.reason,
    ],
    autoOrder: [
      autoOrder.submitted,
      autoOrder.probe,
      autoOrder.slug,
      autoOrder.outcome,
      autoOrder.order_id,
      autoOrder.reason,
    ],
    rows: candidates.map((candidate) => [
      candidate.slug,
      candidate.llm_selected,
      candidate.llm_rank,
      candidate.llm_block_reason,
      candidate.selection_bucket,
      candidate.selection_score,
      candidate.score,
      candidate.spread,
      candidate.seconds_to_end,
      candidate.evidence_status,
      candidate.evidence_result_count,
      Array.isArray(candidate.outcome_prices) ? candidate.outcome_prices.join(",") : "",
    ]),
  });
}

function marketCandidateListSignature(candidates) {
  if (!Array.isArray(candidates) || !candidates.length) return "";
  return candidates.map((candidate) => candidate.slug || "").join("|");
}

function marketCandidateCard(candidate, index, status = {}) {
  const isAnalyzing = status.state === "analyzing";
  const decision = status.last_decision || null;
  const autoOrder = status.last_auto_order || null;
  const prices = Array.isArray(candidate.outcome_prices) ? candidate.outcome_prices : [];
  const outcomes = Array.isArray(candidate.outcomes) ? candidate.outcomes : [];
  const priceText = outcomes.map((outcome, i) => `${outcome} ${fmtNumberCell(prices[i], 4)}`).join(" / ");
  const link = candidate.url ? `<a href="${safe(candidate.url)}" target="_blank" rel="noreferrer">${safe(candidate.slug || "打开")}</a>` : safe(candidate.slug || "-");
  const analyzingBadge = isAnalyzing && candidate.llm_selected ? `<span class="market-candidate-badge is-analyzing"><span class="market-loading-dot"></span>分析中</span>` : "";
  const llmBadge = candidate.llm_selected ? `<span class="market-candidate-badge is-llm">已送LLM #${safe(candidate.llm_rank || "?")}</span>` : "";
  const blockBadge = candidate.llm_block_reason ? `<span class="market-candidate-badge is-blocked">${safe(candidate.llm_block_reason)}</span>` : "";
  const resultBadge = marketCandidateResultBadge(candidate, decision, autoOrder, status);
  const bucketBadge = candidate.selection_bucket ? `<span class="market-candidate-badge">${safe(candidate.selection_bucket)}</span>` : "";
  const selected = String(candidate.slug || "") === marketSelectedCandidateSlug;
  const itemClass = [
    "market-candidate-row",
    candidate.llm_selected ? "pass" : (candidate.llm_block_reason ? "warn" : ""),
    isAnalyzing && candidate.llm_selected ? "is-analyzing" : "",
    selected ? "is-selected" : "",
    selected ? "has-detail" : "",
  ].filter(Boolean).join(" ");
  return `
    <div class="${itemClass}" data-market-candidate-slug="${safe(candidate.slug || "")}">
      <div class="market-candidate-status">
        ${analyzingBadge}${resultBadge}${llmBadge}${bucketBadge}${blockBadge}<span class="market-candidate-badge">rank ${fmtNumberCell(candidate.base_rank || index + 1, 0)}</span>
      </div>
      <div class="market-candidate-main">
        <strong>${safe(candidate.question || "-")}</strong>
        <span>${link}</span>
      </div>
      <div class="market-candidate-prices">${marketCandidatePriceChips(outcomes, prices) || safe(priceText || "price -")}</div>
      <div class="market-candidate-metrics">
        <span>liq ${fmtMoneyCell(candidate.liquidity)}</span>
        <span>vol24h ${fmtMoneyCell(candidate.volume_24h)}</span>
        <span>spread ${fmtNumberCell(candidate.spread, 4)}</span>
        <span>scout ${fmtNumberCell(candidate.selection_score, 3)}</span>
        <span>left ${formatMarketSecondsLeft(candidate.seconds_to_end)}</span>
      </div>
      <div class="market-candidate-actions">
        <button type="button" class="market-detail-button" data-market-detail-slug="${safe(candidate.slug || "")}">${selected ? "收起" : "详情"}</button>
      </div>
      ${selected ? marketCandidateInlineAnalysis(candidate, decision, autoOrder, status) : ""}
    </div>
  `;
}

function marketCandidateResultBadge(candidate, decision, autoOrder, status = {}) {
  const isAnalyzing = status.state === "analyzing";
  const matchedDecision = marketDecisionMatchesCandidate(decision, candidate);
  const matchedOrder = marketAutoOrderMatchesCandidate(autoOrder, candidate);
  if (matchedOrder && autoOrder?.submitted) {
    const label = autoOrder.probe ? "探针已下" : "Paper已下";
    return `<span class="market-candidate-badge is-order">${safe(label)}</span>`;
  }
  if (isAnalyzing && candidate?.llm_selected) return "";
  if (matchedDecision && decision?.decision === "RECOMMEND") {
    return `<span class="market-candidate-badge is-decision">推荐</span>`;
  }
  if (matchedDecision && decision?.decision === "NO_TRADE") {
    return `<span class="market-candidate-badge is-no-trade">不下注</span>`;
  }
  if (candidate?.llm_block_reason) {
    return `<span class="market-candidate-badge is-blocked">拦截</span>`;
  }
  return "";
}

function marketAutoOrderMatchesCandidate(autoOrder, candidate) {
  if (!autoOrder || !candidate) return false;
  const orderSlug = String(autoOrder.slug || autoOrder.selected_slug || "").trim();
  const candidateSlug = String(candidate.slug || "").trim();
  if (orderSlug && candidateSlug && orderSlug === candidateSlug) return true;
  const orderQuestion = String(autoOrder.question || "").trim();
  const candidateQuestion = String(candidate.question || "").trim();
  return Boolean(orderQuestion && candidateQuestion && orderQuestion === candidateQuestion);
}

function marketCandidateInlineAnalysis(candidate, decision, autoOrder, status = {}) {
  const isAnalyzing = status.state === "analyzing";
  const matchedDecision = marketDecisionMatchesCandidate(decision, candidate);
  return `
    <div class="market-candidate-inline-analysis">
      ${isAnalyzing && candidate.llm_selected ? marketCandidateInlineLoading(status) : ""}
      ${marketCandidateInlineStats(candidate)}
      ${marketCandidateInlineEvidence(candidate)}
      ${matchedDecision ? marketCandidateInlineDecision(decision, autoOrder) : marketCandidateInlineLlmStatus(candidate, decision, autoOrder, status)}
    </div>
  `;
}

function marketCandidateInlineLoading(status = {}) {
  return `
    <div class="market-candidate-inline-loading">
      <span class="market-spinner"></span>
      <div>
        <strong>LLM 分析中</strong>
        <span>${fmtNumberCell(status.llm_candidate_count || 0, 0)} 个候选正在等待结构化判断</span>
      </div>
    </div>
  `;
}

function marketCandidateInlineStats(candidate) {
  return `
    <div class="market-candidate-detail-stats">
      ${marketCandidateDetailStat("bucket", candidate.selection_bucket || "-")}
      ${marketCandidateDetailStat("scout", fmtNumberCell(candidate.selection_score, 3))}
      ${marketCandidateDetailStat("基础分", fmtNumberCell(candidate.score, 3))}
      ${marketCandidateDetailStat("剩余", formatMarketSecondsLeft(candidate.seconds_to_end))}
      ${marketCandidateDetailStat("流动性", fmtMoneyCell(candidate.liquidity))}
      ${marketCandidateDetailStat("24h量", fmtMoneyCell(candidate.volume_24h))}
      ${marketCandidateDetailStat("价差", fmtNumberCell(candidate.spread, 4))}
      ${marketCandidateDetailStat("原始rank", fmtNumberCell(candidate.base_rank, 0))}
    </div>
    ${marketCandidateInlineTags("选择标签", Array.isArray(candidate.selection_notes) ? candidate.selection_notes : [], "check")}
  `;
}

function marketCandidateDetailStat(label, value) {
  return `
    <span class="market-candidate-detail-stat">
      <em>${safe(label)}</em>
      <strong>${safe(String(value ?? "-"))}</strong>
    </span>
  `;
}

function marketCandidateInlineDecision(decision, autoOrder) {
  const flags = Array.isArray(decision?.risk_flags) ? decision.risk_flags : [];
  const checks = Array.isArray(decision?.news_checks_needed) ? decision.news_checks_needed : [];
  const decisionText = decision?.decision || "NO_TRADE";
  const autoText = autoOrder?.reason ? safe(autoOrder.reason) : "";
  return `
    <div class="market-candidate-inline-decision">
      <div class="market-candidate-inline-head">
        <span class="market-analysis-decision ${marketAnalysisDecisionClass(decisionText)}">${safe(decisionText)}</span>
        <strong>${safe(decision?.outcome || "-")} · ${fmtNumberCell(decision?.confidence, 4)} · 最高价 ${fmtNumberCell(decision?.max_entry_price, 4)}</strong>
      </div>
      <p>${safe(decision?.reason || "-")}</p>
      ${marketCandidateInlineTags("风险", flags, "risk")}
      ${marketCandidateInlineTags("需核查", checks, "check")}
      ${autoText ? `<div class="market-candidate-inline-execution"><span>执行</span><strong>${autoText}</strong></div>` : ""}
    </div>
  `;
}

function marketCandidateInlineEvidence(candidate) {
  const evidence = candidate?.evidence && typeof candidate.evidence === "object" ? candidate.evidence : null;
  if (!evidence) {
    return `
      <div class="market-candidate-inline-status">
        <span>Web 证据</span>
        <p>该市场最近一轮没有进入 Evidence Scout。</p>
        <strong>未检索</strong>
      </div>
    `;
  }
  const results = Array.isArray(evidence.results) ? evidence.results : [];
  const status = evidence.status || "-";
  const query = evidence.query || "-";
  const notes = Array.isArray(evidence.notes) ? evidence.notes : [];
  return `
    <div class="market-candidate-inline-evidence">
      <div class="market-candidate-inline-head">
        <span class="market-analysis-decision ${status === "ok" ? "is-recommend" : "is-neutral"}">${safe(status)}</span>
        <strong>${fmtNumberCell(evidence.result_count, 0)} 条英文证据 · ${safe(evidence.provider || "-")}</strong>
      </div>
      <p>${safe(query)}</p>
      ${results.length ? `
        <div class="market-evidence-list">
          ${results.slice(0, 4).map((item) => marketEvidenceItem(item)).join("")}
        </div>
      ` : marketCandidateInlineTags("证据提示", notes, "check")}
    </div>
  `;
}

function marketEvidenceItem(item) {
  const source = item.source || item.domain || "source";
  const url = safeHttpUrl(item.url);
  const title = item.title || "-";
  const age = toNumber(item.age_hours);
  const ageText = age == null ? "" : ` · ${fmtNumberCell(age, 1)}h`;
  const titleHtml = url
    ? `<a href="${safe(url)}" target="_blank" rel="noreferrer">${safe(title)}</a>`
    : safe(title);
  return `
    <div class="market-evidence-item">
      <strong>${titleHtml}</strong>
      <span>${safe(source)}${safe(ageText)}</span>
      <p>${safe(item.snippet || "")}</p>
    </div>
  `;
}

function marketCandidateInlineLlmStatus(candidate, decision, autoOrder, status = {}) {
  const isAnalyzing = status.state === "analyzing";
  let message = "该市场当前只在候选列表展示，最近一轮没有进入 LLM 输入。";
  if (candidate.llm_selected && isAnalyzing) {
    message = "该市场已进入本轮 LLM 输入，等待结果返回。";
  } else if (candidate.llm_selected) {
    message = "该市场进入过最近一轮 LLM 输入，整体结果没有选中它。";
  } else if (candidate.llm_block_reason) {
    message = `该市场被本地漏斗拦截：${candidate.llm_block_reason}`;
  }
  const decisionText = decision?.decision ? `整体结果 ${decision.decision}` : "整体结果等待中";
  const execution = autoOrder?.reason ? `执行 ${autoOrder.reason}` : "";
  return `
    <div class="market-candidate-inline-status">
      <span>LLM 状态</span>
      <p>${safe(message)}</p>
      <strong>${safe(decisionText)}${execution ? ` · ${safe(execution)}` : ""}</strong>
    </div>
  `;
}

function marketCandidateInlineTags(label, items, kind) {
  if (!Array.isArray(items) || !items.length) return "";
  return `
    <div class="market-candidate-inline-tags">
      <span>${safe(label)}</span>
      <div>
        ${items.map((item) => `<em class="market-analysis-tag ${safe(kind)}">${safe(item)}</em>`).join("")}
      </div>
    </div>
  `;
}

function marketCandidatePriceChips(outcomes, prices) {
  if (!Array.isArray(outcomes) || !outcomes.length) return "";
  return outcomes.map((outcome, index) => `
    <span class="market-candidate-price">
      <b>${safe(outcome)}</b>
      ${fmtNumberCell(prices[index], 4)}
    </span>
  `).join("");
}

function formatMarketSecondsLeft(value) {
  const seconds = Number(value);
  if (!Number.isFinite(seconds)) return "-";
  if (seconds <= 0) return "0s";
  const days = Math.floor(seconds / 86400);
  if (days >= 1) return `${days}d`;
  const hours = Math.floor(seconds / 3600);
  if (hours >= 1) return `${hours}h`;
  const minutes = Math.floor(seconds / 60);
  if (minutes >= 1) return `${minutes}m`;
  return `${Math.round(seconds)}s`;
}

function renderMarketAnalysis(candidate, decision, autoOrder, status = {}) {
  if (!ids.marketAnalysis) return;
  const isAnalyzing = status.state === "analyzing";
  if (!candidate) {
    ids.marketAnalysis.innerHTML = `<strong>LLM 分析</strong><div class="market-scout-empty">点击候选市场详情查看</div>`;
    return;
  }
  if (isAnalyzing) {
    const count = status.llm_candidate_count || 0;
    const matched = marketDecisionMatchesCandidate(decision, candidate);
    const previous = matched ? marketAnalysisDecisionItem(decision, autoOrder, { title: "上次完成结果", previous: true }) : marketAnalysisCandidateLlmStatus(candidate, decision, autoOrder, status);
    ids.marketAnalysis.innerHTML = `
      <strong>LLM 分析</strong>
      <div class="market-analysis-list">
        <div class="market-analysis-item is-analyzing">
          <div class="market-analysis-loading">
            <span class="market-spinner"></span>
            <div>
              <strong>正在分析 ${fmtNumberCell(count, 0)} 个候选</strong>
              <span>等待 LLM 返回结构化结果</span>
            </div>
          </div>
        </div>
        ${marketAnalysisCandidateDetail(candidate, status)}
        ${previous}
      </div>
    `;
    return;
  }
  const matched = marketDecisionMatchesCandidate(decision, candidate);
  ids.marketAnalysis.innerHTML = `
    <strong>LLM 分析</strong>
    <div class="market-analysis-list">
      ${marketAnalysisCandidateDetail(candidate, status)}
      ${matched ? marketAnalysisDecisionItem(decision, autoOrder, { title: "该市场LLM结果" }) : marketAnalysisCandidateLlmStatus(candidate, decision, autoOrder, status)}
    </div>
  `;
}

function marketDecisionMatchesCandidate(decision, candidate) {
  return Boolean(decision?.selected_slug && candidate?.slug && String(decision.selected_slug) === String(candidate.slug));
}

function marketAnalysisCandidateDetail(candidate, status = {}) {
  const outcomes = Array.isArray(candidate.outcomes) ? candidate.outcomes : [];
  const prices = Array.isArray(candidate.outcome_prices) ? candidate.outcome_prices : [];
  const isAnalyzing = status.state === "analyzing";
  return `
    <div class="market-analysis-item market-analysis-candidate-detail">
      <div class="market-analysis-header">
        <span class="market-analysis-decision ${candidate.llm_selected ? "is-recommend" : "is-neutral"}">${candidate.llm_selected ? `LLM #${safe(candidate.llm_rank || "?")}` : "展示"}</span>
        <strong>${safe(candidate.question || "-")}</strong>
      </div>
      ${isAnalyzing && candidate.llm_selected ? `<div class="market-analysis-inline-loading"><span class="market-loading-dot"></span>该市场正在随本轮候选提交给 LLM</div>` : ""}
      <div class="market-analysis-price-row">${marketCandidatePriceChips(outcomes, prices) || "-"}</div>
      <div class="market-analysis-metrics">
        ${marketAnalysisMetric("bucket", candidate.selection_bucket || "-")}
        ${marketAnalysisMetric("scout", fmtNumberCell(candidate.selection_score, 3))}
        ${marketAnalysisMetric("基础分", fmtNumberCell(candidate.score, 3))}
        ${marketAnalysisMetric("剩余", formatMarketSecondsLeft(candidate.seconds_to_end))}
        ${marketAnalysisMetric("流动性", fmtMoneyCell(candidate.liquidity))}
        ${marketAnalysisMetric("24h量", fmtMoneyCell(candidate.volume_24h))}
        ${marketAnalysisMetric("价差", fmtNumberCell(candidate.spread, 4))}
        ${marketAnalysisMetric("原始rank", fmtNumberCell(candidate.base_rank, 0))}
      </div>
      ${marketAnalysisTagGroup("选择标签", Array.isArray(candidate.selection_notes) ? candidate.selection_notes : [], "check")}
      ${candidate.url ? `<a class="market-analysis-link" href="${safe(candidate.url)}" target="_blank" rel="noreferrer">打开 Polymarket</a>` : ""}
    </div>
  `;
}

function marketAnalysisCandidateLlmStatus(candidate, decision, autoOrder, status = {}) {
  const isAnalyzing = status.state === "analyzing";
  let message = "该市场当前仅展示，最近一轮没有送入 LLM。";
  if (candidate.llm_selected && isAnalyzing) {
    message = "该市场已进入本轮 LLM 输入，正在等待结果。";
  } else if (candidate.llm_selected) {
    message = "该市场已进入最近一轮 LLM 输入，当前整体结果没有选择该市场。";
  } else if (candidate.llm_block_reason) {
    message = `该市场被本地漏斗拦截：${candidate.llm_block_reason}`;
  }
  const decisionText = decision?.decision ? `当前整体结果：${decision.decision}` : "当前还没有整体 LLM 结果";
  const execution = autoOrder?.reason ? `执行：${autoOrder.reason}` : "";
  return `
    <div class="market-analysis-item is-previous">
      <span class="market-analysis-section-label">该市场LLM状态</span>
      <div class="market-analysis-reason">
        <span>状态</span>
        <p>${safe(message)}</p>
      </div>
      <div class="market-analysis-execution">
        <span>整体结果</span>
        <strong>${safe(decisionText)}${execution ? ` · ${safe(execution)}` : ""}</strong>
      </div>
    </div>
  `;
}

function marketAnalysisDecisionItem(decision, autoOrder, options = {}) {
  const flags = Array.isArray(decision.risk_flags) ? decision.risk_flags : [];
  const checks = Array.isArray(decision.news_checks_needed) ? decision.news_checks_needed : [];
  const autoText = autoOrder?.reason ? safe(autoOrder.reason) : "";
  const decisionText = decision.decision || "NO_TRADE";
  const className = [
    decisionText === "RECOMMEND" ? "warn" : "",
    options.previous ? "is-previous" : "",
  ].filter(Boolean).join(" ");
  return `
    <div class="market-analysis-item ${className}">
      ${options.title ? `<span class="market-analysis-section-label">${safe(options.title)}</span>` : ""}
      <div class="market-analysis-header">
        <span class="market-analysis-decision ${marketAnalysisDecisionClass(decisionText)}">${safe(decisionText)}</span>
        <strong>${safe(decision.selected_slug || decision.question || "-")}</strong>
      </div>
      <div class="market-analysis-metrics">
        ${marketAnalysisMetric("方向", decision.outcome || "-")}
        ${marketAnalysisMetric("置信度", fmtNumberCell(decision.confidence, 4))}
        ${marketAnalysisMetric("最高价", fmtNumberCell(decision.max_entry_price, 4))}
        ${marketAnalysisMetric("有效期", `${fmtNumberCell(decision.valid_for_seconds, 0)}s`)}
      </div>
      <div class="market-analysis-reason">
        <span>理由</span>
        <p>${safe(decision.reason || "-")}</p>
      </div>
      ${marketAnalysisTagGroup("风险", flags, "risk")}
      ${marketAnalysisTagGroup("需核查", checks, "check")}
      ${autoText ? `<div class="market-analysis-execution"><span>执行</span><strong>${autoText}</strong></div>` : ""}
    </div>
  `;
}

function marketAnalysisDecisionClass(decision) {
  if (decision === "RECOMMEND") return "is-recommend";
  if (decision === "NO_TRADE") return "is-no-trade";
  return "is-neutral";
}

function marketAnalysisMetric(label, value) {
  return `
    <div class="market-analysis-metric">
      <span>${safe(label)}</span>
      <strong>${safe(String(value ?? "-"))}</strong>
    </div>
  `;
}

function marketAnalysisTagGroup(label, items, kind) {
  if (!Array.isArray(items) || !items.length) return "";
  return `
    <div class="market-analysis-tag-group">
      <span>${safe(label)}</span>
      <div>
        ${items.map((item) => `<em class="market-analysis-tag ${safe(kind)}">${safe(item)}</em>`).join("")}
      </div>
    </div>
  `;
}

function renderMarketRecommendation(decision, autoOrder) {
  if (!ids.marketRecommendation) return;
  if (autoOrder?.submitted && autoOrder?.probe) {
    ids.marketRecommendation.innerHTML = `
      <strong>推荐下注</strong>
      <div class="market-recommendation-list">
        <div class="market-recommendation-item warn">
          <strong>Paper 探针 · ${safe(autoOrder.outcome || "-")} · ${fmtNumberCell(autoOrder.confidence, 4)}</strong>
          <span>${safe(autoOrder.question || autoOrder.slug || "-")}</span>
          <span>入场价 ${fmtNumberCell(autoOrder.entry_price, 4)} · stake ${fmtMoneyCell(autoOrder.stake)}</span>
          <span>订单 ${safe(autoOrder.order_id || "-")} · ${safe(autoOrder.reason || "探针放行")}</span>
        </div>
      </div>
    `;
    return;
  }
  if (!decision || decision.decision !== "RECOMMEND") {
    ids.marketRecommendation.innerHTML = `<strong>推荐下注</strong><div class="market-scout-empty">暂无推荐</div>`;
    return;
  }
  const submitted = Boolean(autoOrder?.submitted);
  ids.marketRecommendation.innerHTML = `
    <strong>推荐下注</strong>
    <div class="market-recommendation-list">
      <div class="market-recommendation-item ${submitted ? "pass" : "warn"}">
        <strong>${safe(decision.outcome || "-")} · ${fmtNumberCell(decision.confidence, 4)}</strong>
        <span>${safe(decision.question || decision.selected_slug || "-")}</span>
        <span>最高入场价 ${fmtNumberCell(decision.max_entry_price, 4)}</span>
        <span>Paper ${submitted ? `已执行 订单 ${safe(autoOrder?.order_id || "-")}` : `未执行 ${safe(autoOrder?.reason || "等待 Paper 开关")}`}</span>
      </div>
    </div>
  `;
}

function renderMarketPaperOrders(rows, meta = {}) {
  if (!ids.marketPaperOrders) return;
  const visibleFields = marketPaperOrderFields.filter((field) => selectedFields.marketPaperOrder.includes(field.key));
  if (ids.marketPaperOrdersMeta) {
    ids.marketPaperOrdersMeta.textContent = `${fmtNumberCell(meta.total || rows.length, 0)} 条`;
  }
  if (ids.marketPaperOrdersHead) {
    ids.marketPaperOrdersHead.innerHTML = `<tr>${visibleFields.map((field) => `<th class="${field.cellClass || ""}">${safe(field.label)}</th>`).join("")}</tr>`;
  }
  if (!rows.length) {
    ids.marketPaperOrders.innerHTML = `<tr><td colspan="${Math.max(1, visibleFields.length)}" class="empty">暂无 Paper 下注记录</td></tr>`;
    return;
  }
  ids.marketPaperOrders.innerHTML = rows.map((row) => `
    <tr>
      ${visibleFields.map((field) => `<td class="${field.cellClass || ""}">${field.render(row)}</td>`).join("")}
    </tr>
  `).join("");
}

function marketOrderQuestionCell(row) {
  const text = row.question || row.round_id || "-";
  const href = officialMarketUrl(row);
  if (!href) return safe(text);
  return `<a class="market-link" href="${safe(href)}" target="_blank" rel="noreferrer">${safe(text)}</a>`;
}

function marketSettlementBadge(row) {
  const result = String(row?.settlement_result || "OPEN").toLowerCase().replaceAll("_", "-");
  const label = row?.settlement_result_label || (row?.trade_id ? "未结算" : "无持仓");
  return `<span class="market-settlement-badge is-${safe(result)}">${safe(label)}</span>`;
}

function renderMarketLiveOrders(live = {}) {
  if (ids.marketLiveOrdersMeta) ids.marketLiveOrdersMeta.textContent = live.locked ? "已锁定" : "0 条";
  if (!ids.marketLiveOrders) return;
  ids.marketLiveOrders.textContent = live.message || "市场页实盘自动下注未接入";
}

async function withButtonLoading(button, task, after = null) {
  if (!button) return task();
  const wasDisabled = button.disabled;
  button.disabled = true;
  button.classList.add("is-loading");
  button.setAttribute("aria-busy", "true");
  try {
    return await task();
  } finally {
    button.classList.remove("is-loading");
    button.removeAttribute("aria-busy");
    button.disabled = wasDisabled;
    if (typeof after === "function") after();
  }
}

function fmtLeft(endsAt) {
  const left = Math.max(0, Math.round(endsAt - Date.now() / 1000));
  const m = Math.floor(left / 60);
  const s = String(left % 60).padStart(2, "0");
  return `${m}:${s}`;
}

function sideClass(side) {
  return side === "Up" || side === "UP" ? "positive" : side === "Down" || side === "DOWN" ? "negative" : "";
}

function setMetric(el, value, formatter = money, classResolver = cls) {
  if ((hasSeparatePaperLedger(accountScope) || isCrossingPaperStrategy(accountScope)) && toNumber(value) == null) {
    const frame = metricAnimations.get(el)?.frame;
    if (frame) cancelAnimationFrame(frame);
    metricAnimations.delete(el);
    delete el.dataset.metricReady;
    delete el.dataset.metricValue;
    el.textContent = "—";
    el.className = "";
    return;
  }
  animateMetric(el, toNumber(value) || 0, formatter, classResolver);
}

function animateMetric(el, value, formatter = money, classResolver = null) {
  const target = Number.isFinite(value) ? value : 0;
  const existing = metricAnimations.get(el);
  if (existing?.frame) cancelAnimationFrame(existing.frame);
  const ready = el.dataset.metricReady === "true";
  const from = ready ? Number(el.dataset.metricValue || target) : target;
  const renderValue = (nextValue) => {
    el.textContent = formatMetricValue(formatter, nextValue);
    el.className = classResolver ? classResolver(nextValue) : "";
  };
  if (!ready || Math.abs(from - target) < 0.000001) {
    el.dataset.metricReady = "true";
    el.dataset.metricValue = String(target);
    renderValue(target);
    metricAnimations.set(el, { value: target, frame: null });
    return;
  }

  const startedAt = performance.now();
  el.classList.add("metric-animating");
  const step = (timestamp) => {
    const progress = Math.min(1, (timestamp - startedAt) / METRIC_ANIMATION_MS);
    const eased = 1 - Math.pow(1 - progress, 3);
    const nextValue = from + (target - from) * eased;
    renderValue(nextValue);
    el.dataset.metricValue = String(nextValue);
    if (progress < 1) {
      const frame = requestAnimationFrame(step);
      metricAnimations.set(el, { value: nextValue, frame });
      return;
    }
    el.classList.remove("metric-animating");
    el.dataset.metricValue = String(target);
    renderValue(target);
    metricAnimations.set(el, { value: target, frame: null });
  };
  const frame = requestAnimationFrame(step);
  metricAnimations.set(el, { value: from, frame });
}

function formatMetricValue(formatter, value) {
  if (typeof formatter === "function") return formatter(value);
  if (formatter && typeof formatter.format === "function") return formatter.format(value);
  return String(value);
}

function normalizeAppPage(value) {
  const page = String(value || "").replace(/^#/, "").trim().toLowerCase();
  return APP_PAGE_KEYS.has(page) ? page : "bot";
}

function locationAppPage() {
  const hash = window.location.hash;
  const page = normalizeAppPage(hash);
  if (hash && hash !== `#${page}`) {
    window.history.replaceState({ page }, "", `#${page}`);
  }
  return page;
}

function setActiveAppPage(page, options = {}) {
  const nextPage = normalizeAppPage(page);
  activeAppPage = nextPage;
  for (const button of ids.navItems || []) {
    const selected = button.dataset.navPage === nextPage;
    button.classList.toggle("is-active", selected);
    if (selected) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  for (const [key, element] of [
    ["bot", ids.botPage],
    ["market", ids.marketPage],
    ["samples", ids.samplePage],
    ["copy", document.getElementById("copy-page")],
    ["kelly", document.getElementById("kelly-page")],
    ["status", ids.statusPage],
  ]) {
    if (!element) continue;
    const selected = key === nextPage;
    element.classList.toggle("is-active", selected);
    element.classList.toggle("is-hidden", !selected);
    element.setAttribute("aria-hidden", selected ? "false" : "true");
  }
  document.body.dataset.page = nextPage;
  window.CopyPaper?.setVisible(nextPage === "copy");
  window.KellyPaper?.setVisible(nextPage === "kelly");
  if (options.syncHash !== false) {
    const hash = `#${nextPage}`;
    if (window.location.hash !== hash) {
      window.history.pushState({ page: nextPage }, "", hash);
    }
  }
  if (nextPage === "bot" && latestStatus) {
    renderAll(latestStatus, { force: true, forceChart: true });
  }
  if (nextPage === "samples" && latestStatus) {
    window.setTimeout(() => renderSampleProgress(latestStatus.runtime || {}, { force: true }), 120);
    window.setTimeout(() => loadSampleCandidates({ renderLoading: true }).catch(showError), 160);
  }
  if (nextPage === "market") {
    window.setTimeout(() => loadMarketLlmTerminal(true).catch(showError), 80);
    window.setTimeout(() => loadMarketScoutState(true).catch(showError), 120);
  }
  if (nextPage === "status") {
    renderPolymarketStatus();
    window.setTimeout(() => loadPolymarketStatus(true).catch(handlePolymarketStatusError), 120);
  }
}

function marketPageActive() {
  return document.body?.dataset?.page === "market";
}

function statusPageActive() {
  return activeAppPage === "status";
}

function renderPolymarketStatus() {
  renderPolymarketStatusPill();
  if (!ids.polymarketStatusSummary && !ids.polymarketIncidentList && !ids.polymarketStatusDiagnostics) return;
  const data = polymarketStatus;
  if (!data) {
    if (ids.polymarketStatusMeta) ids.polymarketStatusMeta.textContent = "等待官方状态";
    if (ids.polymarketStatusSummary) ids.polymarketStatusSummary.innerHTML = `<div class="status-empty">等待 Polymarket 状态数据</div>`;
    if (ids.polymarketIncidentMeta) ids.polymarketIncidentMeta.textContent = "0 条";
    if (ids.polymarketIncidentList) ids.polymarketIncidentList.innerHTML = `<div class="status-empty">暂无事件数据</div>`;
    if (ids.polymarketStatusDiagnostics) ids.polymarketStatusDiagnostics.innerHTML = `<div class="status-empty">等待接口响应</div>`;
    return;
  }

  const status = String(data.summary_status || data.page?.status || "UNKNOWN").toUpperCase();
  const severity = polymarketStatusSeverity(data);
  const incidents = Array.isArray(data.activeIncidents) ? data.activeIncidents : [];
  const statusLabel = polymarketSummaryLabel(status, data);
  const checkedAt = formatStatusTimestamp(data.checked_at);
  const fetchedAt = formatStatusTimestamp(data.fetched_at);
  const cacheAge = formatStatusAge(data.cache_age_seconds);
  const latency = toNumber(data.latency_ms);
  if (ids.polymarketStatusMeta) {
    const cacheText = data.stale ? "状态过期" : data.cached ? "使用缓存" : "刚刚刷新";
    ids.polymarketStatusMeta.textContent = `${cacheText} · 检查 ${checkedAt}`;
  }
  if (ids.polymarketStatusOfficial) {
    ids.polymarketStatusOfficial.href = safeHttpUrl(data.page?.url) || "https://status.polymarket.com";
  }
  if (ids.polymarketStatusSummary) {
    ids.polymarketStatusSummary.innerHTML = `
      <div class="status-summary-card ${severity}">
        <span>总体状态</span>
        <strong>${safe(statusLabel)}</strong>
        <small>${safe(status)}</small>
      </div>
      <div class="status-summary-card ${incidents.length ? "warn" : "ok"}">
        <span>活跃事件</span>
        <strong>${number.format(incidents.length)}</strong>
        <small>${incidents.length ? "需要关注" : "暂无事件"}</small>
      </div>
      <div class="status-summary-card">
        <span>官方更新时间</span>
        <strong>${safe(fetchedAt)}</strong>
        <small>${safe(cacheAge)}</small>
      </div>
      <div class="status-summary-card">
        <span>后端延迟</span>
        <strong>${latency == null ? "-" : `${safe(number.format(latency))} ms`}</strong>
        <small>${data.cached ? "缓存命中" : "官方请求"}</small>
      </div>
    `;
  }
  renderPolymarketIncidents(incidents, data);
  renderPolymarketDiagnostics(data);
}

function renderPolymarketStatusPill() {
  if (!ids.polymarketStatusPill) return;
  const data = polymarketStatus;
  const severity = polymarketStatusSeverity(data);
  ids.polymarketStatusPill.className = `polymarket-status-pill ${severity}`;
  if (!data) {
    ids.polymarketStatusPill.textContent = "Polymarket 读取中";
    ids.polymarketStatusPill.title = "等待状态接口响应";
    return;
  }
  const status = String(data.summary_status || data.page?.status || "UNKNOWN").toUpperCase();
  ids.polymarketStatusPill.textContent = `Polymarket ${polymarketSummaryLabel(status, data)}`;
  ids.polymarketStatusPill.title = `${status} · 检查 ${formatStatusTimestamp(data.checked_at)}`;
}

function renderPolymarketIncidents(incidents, data) {
  if (ids.polymarketIncidentMeta) ids.polymarketIncidentMeta.textContent = `${number.format(incidents.length)} 条`;
  if (!ids.polymarketIncidentList) return;
  if (!incidents.length) {
    const message = data.ok ? "当前无活跃事件" : "状态接口异常，暂无可用事件列表";
    ids.polymarketIncidentList.innerHTML = `<div class="status-empty">${safe(message)}</div>`;
    return;
  }
  ids.polymarketIncidentList.innerHTML = incidents.map((incident) => {
    const impact = String(incident.impact || "UNKNOWN").toUpperCase();
    const status = String(incident.status || "UNKNOWN").toUpperCase();
    const href = safeHttpUrl(incident.url);
    const link = href ? `<a href="${safe(href)}" target="_blank" rel="noopener">查看官方事件</a>` : "";
    return `
      <article class="incident-card ${polymarketIncidentSeverity(incident)}">
        <div class="incident-card-head">
          <div>
            <strong>${safe(incident.name || "未命名事件")}</strong>
            <span>${safe(polymarketIncidentStatusLabel(status))}</span>
          </div>
          <span class="incident-impact">${safe(polymarketImpactLabel(impact))}</span>
        </div>
        <div class="incident-card-grid">
          <span>开始<strong>${safe(formatIncidentTimestamp(incident.started))}</strong></span>
          <span>更新<strong>${safe(formatIncidentTimestamp(incident.updatedAt))}</strong></span>
          <span>状态<strong>${safe(status)}</strong></span>
          <span>影响<strong>${safe(impact)}</strong></span>
        </div>
        ${link}
      </article>
    `;
  }).join("");
}

function renderPolymarketDiagnostics(data) {
  if (!ids.polymarketStatusDiagnostics) return;
  const rows = [
    ["代理接口", "/api/polymarket-status"],
    ["官方接口", data.source_url || "https://status.polymarket.com/v3/summary.json"],
    ["拉取结果", data.ok ? "成功" : `失败：${data.error || "未知错误"}`],
    ["缓存状态", data.stale ? "过期缓存" : data.cached ? "缓存命中" : "新鲜数据"],
    ["检查时间", formatStatusTimestamp(data.checked_at)],
    ["官方拉取", formatStatusTimestamp(data.fetched_at)],
  ];
  ids.polymarketStatusDiagnostics.innerHTML = rows.map(([label, value]) => `
    <div class="diagnostic-row">
      <span>${safe(label)}</span>
      <strong>${safe(value)}</strong>
    </div>
  `).join("");
}

async function loadPolymarketStatus(force = false) {
  if (polymarketStatusInFlight) return;
  const now = Date.now();
  if (!force && polymarketStatusLastFetchMs && now - polymarketStatusLastFetchMs < POLYMARKET_STATUS_REFRESH_MS) return;
  polymarketStatusInFlight = true;
  try {
    const params = force ? "?refresh=true" : "";
    const res = await fetch(`/api/polymarket-status${params}`);
    syncStatusClock(res, now);
    const data = await res.json().catch(() => ({ ok: false, error: `polymarket status HTTP ${res.status}` }));
    if (!res.ok) throw new Error(data.error || `polymarket status HTTP ${res.status}`);
    polymarketStatus = data;
    polymarketStatusLastFetchMs = Date.now();
  } catch (error) {
    if (polymarketStatus) {
      polymarketStatus = {
        ...polymarketStatus,
        ok: false,
        stale: true,
        error: error.message,
        checked_at: Date.now() / 1000,
      };
    } else {
      polymarketStatus = {
        ok: false,
        stale: false,
        cached: false,
        error: error.message,
        checked_at: Date.now() / 1000,
        fetched_at: null,
        page: { name: "Polymarket", url: "https://status.polymarket.com", status: "UNKNOWN" },
        summary_status: "UNKNOWN",
        activeIncidents: [],
        incident_count: 0,
      };
    }
    throw error;
  } finally {
    polymarketStatusInFlight = false;
    renderPolymarketStatus();
  }
}

function handlePolymarketStatusError(error) {
  console.warn("[polymarket-status] refresh failed", error);
  renderPolymarketStatus();
}

function polymarketStatusSeverity(data) {
  if (!data) return "is-loading";
  if (!data.ok && !data.stale) return "error";
  if (data.stale) return "stale";
  const status = String(data.summary_status || data.page?.status || "").toUpperCase();
  const incidents = Array.isArray(data.activeIncidents) ? data.activeIncidents : [];
  if (incidents.some((incident) => polymarketIncidentSeverity(incident) === "error")) return "error";
  if (status === "UP" || status === "OPERATIONAL") return incidents.length ? "warn" : "ok";
  if (status === "HASISSUES" || incidents.length) return "warn";
  if (status === "UNDERMAINTENANCE" || status === "MAINTENANCE") return "stale";
  return "error";
}

function polymarketIncidentSeverity(incident) {
  const impact = String(incident?.impact || "").toUpperCase();
  if (impact.includes("CRITICAL") || impact.includes("MAJOR") || impact.includes("OUTAGE")) return "error";
  if (impact.includes("DEGRADED") || impact.includes("MINOR") || impact.includes("PERFORMANCE")) return "warn";
  return "stale";
}

function polymarketSummaryLabel(status, data) {
  if (data?.stale) return "状态过期";
  if (data && !data.ok) return "读取失败";
  const labels = {
    UP: "正常",
    OPERATIONAL: "正常",
    HASISSUES: "有异常",
    UNDERMAINTENANCE: "维护中",
    MAINTENANCE: "维护中",
    UNKNOWN: "未知",
  };
  return labels[String(status || "UNKNOWN").toUpperCase()] || "未知";
}

function polymarketImpactLabel(impact) {
  const labels = {
    NONE: "无影响",
    MINOR: "轻微影响",
    MAJOR: "严重影响",
    CRITICAL: "关键影响",
    DEGRADEDPERFORMANCE: "性能下降",
    PARTIALOUTAGE: "部分中断",
    MAJOROUTAGE: "严重中断",
  };
  return labels[String(impact || "UNKNOWN").toUpperCase()] || "未知影响";
}

function polymarketIncidentStatusLabel(status) {
  const labels = {
    INVESTIGATING: "调查中",
    IDENTIFIED: "已定位",
    MONITORING: "监控中",
    RESOLVED: "已恢复",
    UNKNOWN: "未知状态",
  };
  return labels[String(status || "UNKNOWN").toUpperCase()] || "未知状态";
}

function formatStatusTimestamp(seconds) {
  const parsed = toNumber(seconds);
  if (parsed == null) return "-";
  return new Date(parsed * 1000).toLocaleString("zh-CN", { hour12: false });
}

function formatIncidentTimestamp(value) {
  const text = String(value || "").trim();
  if (!text) return "-";
  const parsedMs = Date.parse(text);
  if (!Number.isFinite(parsedMs)) return text;
  return new Date(parsedMs).toLocaleString("zh-CN", { hour12: false });
}

function formatStatusAge(seconds) {
  const parsed = toNumber(seconds);
  if (parsed == null) return "-";
  if (parsed < 1) return "刚刚";
  if (parsed < 60) return `${Math.round(parsed)} 秒前`;
  if (parsed < 3600) return `${Math.floor(parsed / 60)} 分钟前`;
  return `${Math.floor(parsed / 3600)} 小时前`;
}

function createRealtimeSignalState() {
  return {
    market_slug: "",
    started_at_ms: null,
    last_event_at_ms: null,
    market_event_count: 0,
    price_event_count: 0,
    counts: {
      book: 0,
      best_bid_ask: 0,
      price_change: 0,
      last_trade_price: 0,
      market_resolved: 0,
      price_tick: 0,
    },
    last_trade: null,
    trades: [],
    events: [],
    price_ticks: [],
  };
}

function resetRealtimeSignalForMarket(market = activeMarket) {
  realtimeSignalState = createRealtimeSignalState();
  realtimeSignalState.market_slug = market?.slug || market?.round_id || "";
  realtimeSignalState.started_at_ms = Date.now();
}

function recordRealtimeMarketEvent(message, details = {}) {
  if (!message?.event_type) return;
  if (realtimeSignalState.market_slug !== (activeMarket?.slug || activeMarket?.round_id || "")) {
    resetRealtimeSignalForMarket(activeMarket);
  }
  const now = Date.now();
  const type = String(message.event_type || "");
  realtimeSignalState.last_event_at_ms = now;
  realtimeSignalState.market_event_count += 1;
  realtimeSignalState.counts[type] = (realtimeSignalState.counts[type] || 0) + 1;
  const side = details.side || tokenSide(message.asset_id) || "";
  const eventRow = {
    at_ms: now,
    type,
    side,
    price: details.price ?? message.price ?? message.best_ask ?? message.best_bid ?? null,
    size: details.size ?? message.size ?? null,
    action: details.action || message.side || "",
    source: "polymarket-market-ws",
  };
  if (type === "last_trade_price") {
    const trade = {
      ...eventRow,
      price: toNumber(message.price),
      size: toNumber(message.size),
      notional: (toNumber(message.price) || 0) * (toNumber(message.size) || 0),
      action: String(message.side || "").toUpperCase(),
    };
    realtimeSignalState.last_trade = trade;
    realtimeSignalState.trades.unshift(trade);
    realtimeSignalState.trades = realtimeSignalState.trades.slice(0, REALTIME_SIGNAL_EVENT_LIMIT);
    eventRow.price = trade.price;
    eventRow.size = trade.size;
    eventRow.action = trade.action;
  }
  realtimeSignalState.events.unshift(eventRow);
  realtimeSignalState.events = realtimeSignalState.events.slice(0, REALTIME_SIGNAL_EVENT_LIMIT);
}

function recordRealtimePriceEvent(source, value, updatedAtMs = Date.now()) {
  const parsed = toNumber(value);
  if (parsed == null) return;
  if (realtimeSignalState.market_slug !== (activeMarket?.slug || activeMarket?.round_id || "")) {
    resetRealtimeSignalForMarket(activeMarket);
  }
  const now = Date.now();
  const row = {
    at_ms: now,
    updated_at_ms: updatedAtMs,
    type: "price_tick",
    source,
    value: parsed,
  };
  realtimeSignalState.last_event_at_ms = now;
  realtimeSignalState.price_event_count += 1;
  realtimeSignalState.counts.price_tick = (realtimeSignalState.counts.price_tick || 0) + 1;
  realtimeSignalState.price_ticks.unshift(row);
  realtimeSignalState.price_ticks = realtimeSignalState.price_ticks.slice(0, REALTIME_SIGNAL_EVENT_LIMIT);
  realtimeSignalState.events.unshift(row);
  realtimeSignalState.events = realtimeSignalState.events.slice(0, REALTIME_SIGNAL_EVENT_LIMIT);
}

function realtimeTradePressure(now = Date.now()) {
  const cutoff = now - REALTIME_SIGNAL_RECENT_WINDOW_MS;
  let up = 0;
  let down = 0;
  for (const trade of realtimeSignalState.trades) {
    if (!trade.at_ms || trade.at_ms < cutoff) continue;
    const notional = Number(trade.notional || 0);
    if (!Number.isFinite(notional) || notional <= 0) continue;
    const action = String(trade.action || "").toUpperCase();
    if ((trade.side === "Up" && action === "BUY") || (trade.side === "Down" && action === "SELL")) up += notional;
    if ((trade.side === "Down" && action === "BUY") || (trade.side === "Up" && action === "SELL")) down += notional;
  }
  const total = up + down;
  const score = total > 0 ? (up - down) / total : 0;
  const direction = score >= 0.2 ? "Up" : score <= -0.2 ? "Down" : "Balanced";
  return { up, down, total, score, direction };
}

function realtimeExternalState() {
  const chainlink = toNumber(priceState.chainlink);
  const okx = toNumber(priceState.okx);
  const binance = toNumber(priceState.binance_market) ?? toNumber(priceState.binance);
  const target = marketTargetPrice(activeMarket) ?? toNumber(priceState.target_price);
  return {
    chainlink_target_bps: chainlink != null && target ? ((chainlink - target) / target) * 10_000 : null,
    okx_chainlink_bps: okx != null && chainlink ? ((okx - chainlink) / chainlink) * 10_000 : null,
    binance_chainlink_bps: binance != null && chainlink ? ((binance - chainlink) / chainlink) * 10_000 : null,
  };
}

function realtimeDirectionProbability(now = Date.now()) {
  const marketUp = realtimeMarketImpliedUp();
  const target = marketTargetPrice(activeMarket) ?? toNumber(priceState.target_price);
  const current = toNumber(priceState.chainlink) ?? toNumber(priceState.binance_market) ?? toNumber(priceState.binance) ?? toNumber(priceState.okx);
  const secondsLeft = activeMarket?.end_ts ? Math.max(0, activeMarket.end_ts - now / 1000) : null;
  const distanceBps = current != null && target ? ((current - target) / target) * 10_000 : null;
  const scale = secondsLeft != null ? Math.max(1.0, 12.0 * Math.sqrt(Math.max(secondsLeft, 1) / 300)) : 8.0;
  const targetUp = distanceBps == null ? null : logisticProbability(distanceBps, scale);
  const pressure = realtimeTradePressure(now);
  const pressureUp = pressure.total > 0 ? clamp01((pressure.score + 1) / 2) : null;
  const external = realtimeExternalState();
  const residuals = [external.okx_chainlink_bps, external.binance_chainlink_bps].filter((value) => toNumber(value) != null);
  const residualAvg = residuals.length ? residuals.reduce((sum, value) => sum + Number(value), 0) / residuals.length : null;
  const externalLeadUp = residualAvg == null ? null : logisticProbability(residualAvg, 6.0);
  const combined = weightedProbability([
    [marketUp, 0.45],
    [targetUp, 0.35],
    [pressureUp, 0.15],
    [externalLeadUp, 0.05],
  ]);
  const direction = combined == null ? "Balanced" : combined >= 0.55 ? "Up" : combined <= 0.45 ? "Down" : "Balanced";
  return {
    direction,
    combined_up: combined,
    combined_down: combined == null ? null : 1 - combined,
    market_up: marketUp,
    target_up: targetUp,
    pressure_up: pressureUp,
    external_lead_up: externalLeadUp,
    pressure,
    current_price: current,
    target_price: target,
    distance_bps: distanceBps,
    seconds_left: secondsLeft,
    latency_ms: realtimeSignalState.last_event_at_ms ? Math.max(0, now - realtimeSignalState.last_event_at_ms) : null,
    updated_at_ms: realtimeSignalState.last_event_at_ms,
  };
}

function realtimeMarketImpliedUp() {
  const upMid = quoteMid("Up");
  if (upMid != null) return upMid;
  const downMid = quoteMid("Down");
  return downMid == null ? null : clamp01(1 - downMid);
}

function quoteMid(side) {
  const quote = quotes[side] || {};
  const bid = toNumber(quote.best_bid);
  const ask = toNumber(quote.best_ask);
  if (bid != null && ask != null) return clamp01((bid + ask) / 2);
  if (bid != null) return clamp01(bid);
  if (ask != null) return clamp01(ask);
  return null;
}

function logisticProbability(value, scale) {
  const normalizedScale = Math.max(0.1, Number(scale) || 1);
  return clamp01(1 / (1 + Math.exp(-Number(value) / normalizedScale)));
}

function weightedProbability(rows) {
  const available = rows.filter(([value, weight]) => toNumber(value) != null && Number(weight) > 0);
  if (!available.length) return null;
  const totalWeight = available.reduce((sum, [, weight]) => sum + Number(weight), 0);
  if (totalWeight <= 0) return null;
  return clamp01(available.reduce((sum, [value, weight]) => sum + Number(value) * Number(weight), 0) / totalWeight);
}

function clamp01(value) {
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return 0;
  return Math.max(0, Math.min(1, parsed));
}

function renderMetrics(metrics = {}) {
  if (window.ManagedLiveUI?.active(latestStatus)) {
    window.ManagedLiveUI.renderMetrics(metrics);
    return;
  }
  setMetric(ids.totalEquity, metrics.total_equity, money, null);
  setMetric(ids.totalPnl, metrics.total_pnl, signedMoney, cls);
  setMetric(ids.unrealizedPnl, metrics.unrealized_pnl, signedMoney, cls);
  ids.unrealizedPnl.title = metrics.valuation_missing ? "等待完整盘口净估值" : metrics.valuation_cached ? "部分持仓沿用上次估值，等待新盘口或官方结算" : "";
  setMetric(ids.cashBalance, metrics.cash_balance, money, null);
  setMetric(ids.reservedCash, metrics.reserved_cash, money, null);
  setMetric(ids.openRisk, metrics.open_risk, money, null);
  const waitingForSettlement = isCrossingPaperStrategy(accountScope) && !metrics.settled_trades;
  setMetric(ids.winRate, waitingForSettlement ? null : metrics.win_rate, percentText, null);
  setMetric(ids.maxDrawdown, metrics.max_drawdown, money, null);
}

function renderAccountScope(data = latestStatus) {
  const options = accountScopeOptions(data);
  if (!options.some((option) => option.value === accountScope)) {
    const parsed = parseAccountScope(accountScope);
    const live = parsed.scope === "live" ? liveVariant(data) : null;
    accountScope = "main";
    equityCurveRows = [];
    equityCurveMeta = {};
    lastEquityCurveFetchMs = 0;
  }
  const optionsKey = options.map((option) => `${option.value}:${option.label}`).join("|");
  if (ids.accountScopeSelect && optionsKey !== accountScopeOptionsKey) {
    ids.accountScopeSelect.innerHTML = options
      .map((option) => `<option value="${safe(option.value)}">${safe(option.label)}</option>`)
      .join("");
    accountScopeOptionsKey = optionsKey;
  }
  if (ids.accountScopeSelect) ids.accountScopeSelect.value = accountScope;
  const current = accountScopeMeta(data);
  if (ids.accountScopeLabel) ids.accountScopeLabel.textContent = current.label;
  if (ids.accountScopeSource) ids.accountScopeSource.textContent = current.source;
  if (ids.paperOnly) ids.paperOnly.textContent = window.ManagedLiveUI?.active(data)
    ? hasSeparatePaperLedger(accountScope) ? current.label : "真实钱包资产 · 所有实盘策略共享"
    : parseAccountScope(accountScope).scope === "live" ? `${current.label} · Live` : `${current.label} · Paper`;
  renderDataScopeOptions(data);
}

function renderDataScopeOptions(data = latestStatus) {
  const options = tableScopeOptions(data);
  const optionsKey = options.map((option) => `${option.value}:${option.label}`).join("|");
  if (optionsKey === tableScopeOptionsKey) return;
  tableScopeOptionsKey = optionsKey;
  for (const [select, current] of [
    [ids.openDataScope, openDataScope],
    [ids.orderDataScope, orderDataScope],
    [ids.recentDataScope, recentDataScope],
  ]) {
    if (!select) continue;
    select.innerHTML = options.map((option) => `<option value="${safe(option.value)}">${safe(option.label)}</option>`).join("");
    const parsed = parseAccountScope(current);
    const live = parsed.scope === "live" ? liveVariant(data) : null;
    select.value = options.some((option) => option.value === current)
      ? current
      : live
        ? `live:${live.variant_id || LIVE_REAL_DEFAULT_STRATEGY_ID}`
        : "main";
  }
  if (!options.some((option) => option.value === openDataScope)) {
    const live = parseAccountScope(openDataScope).scope === "live" ? liveVariant(data) : null;
    openDataScope = live ? `live:${live.variant_id || LIVE_REAL_DEFAULT_STRATEGY_ID}` : "main";
  }
  if (!options.some((option) => option.value === orderDataScope)) {
    const live = parseAccountScope(orderDataScope).scope === "live" ? liveVariant(data) : null;
    orderDataScope = live ? `live:${live.variant_id || LIVE_REAL_DEFAULT_STRATEGY_ID}` : "main";
  }
  if (!options.some((option) => option.value === recentDataScope)) {
    const live = parseAccountScope(recentDataScope).scope === "live" ? liveVariant(data) : null;
    recentDataScope = live ? `live:${live.variant_id || LIVE_REAL_DEFAULT_STRATEGY_ID}` : "main";
  }
}

function accountScopeOptions(data = latestStatus) {
  return [{ value: "main", label: "主账户" }, ...strategyExperimentVariants(data).map(row => ({
    value: `experiment:${row.variant_id}`, label: row.combo || row.variant_id,
  }))];
}

function tableScopeOptions(data = latestStatus) {
  return accountScopeOptions(data);
}

function strategyExperimentVariants(data = latestStatus) {
  const rows = data?.runtime?.strategy_experiments?.variants;
  const variants = (Array.isArray(rows) ? rows : [])
    .filter(variant => variant && typeof variant === "object" && !isDeprecatedStrategyVariant(variant));
  const paper = exitSettlePaper?.variant;
  const liveSupports = data?.runtime?.managed_live?.settings?.strategies?.[EXIT_SETTLE_ID];
  if (!variants.some(row => row.variant_id === EXIT_SETTLE_ID) && (paper || exitSettlePaper?.enabled || liveSupports)) variants.push({
    variant_id: EXIT_SETTLE_ID, combo: "拿到官方结算", role: "按预测方向限价买入，持有到官方结算",
    ...paper, last_error: exitSettlePaperError || exitSettlePaper?.reason || paper?.last_error,
  });
  const strong = window.FirstStrongPaper;
  if (strong && !variants.some(row => row.variant_id === strong.id)) variants.push(strong.variant());
  return variants;
}

function isFirstStrongScope(scope) {
  return scope === "experiment:MAIN_FIRST_STRONG";
}

function hasSeparatePaperLedger(scope) {
  return isExitSettleScope(scope) || isFirstStrongScope(scope);
}

function isExitSettleScope(scope) {
  return scope === "experiment:" + EXIT_SETTLE_ID;
}

async function refreshExitSettlePaper() {
  const now = Date.now();
  if (document.hidden || activeAppPage !== "bot" || exitSettlePaperRequest || now - exitSettlePaperAttempt < 10_000) return;
  exitSettlePaperRequest = true;
  exitSettlePaperAttempt = now;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 8_000);
  try {
    const response = await fetch("/api/exit-settle-paper", { cache: "no-store", signal: controller.signal });
    if (!response.ok) throw new Error("Paper 账本暂时未能更新");
    const next = await response.json();
    exitSettlePaper = next;
    exitSettlePaperError = next.available === false && next.enabled ? (next.reason || "Paper 账本暂不可用") : "";
  } catch {
    exitSettlePaperError = exitSettlePaper?.available ? "正在重试，显示上次读取的 Paper 记录" : "正在连接 Paper 账本";
  } finally {
    clearTimeout(timer);
    exitSettlePaperRequest = false;
  }
  renderAll(latestStatus, { force: true, forceChart: true });
}

function isDeprecatedStrategyVariant(variant) {
  const variantId = String(variant?.variant_id || "").toUpperCase();
  const family = String(variant?.strategy_family || "").toUpperCase();
  const combo = String(variant?.combo || "").toUpperCase();
  if (DEPRECATED_STRATEGY_VARIANT_IDS.has(variantId)) return true;
  return (
    variantId.startsWith("PAIR_") ||
    family === "PAIR" ||
    combo.startsWith("PAIR +") ||
    combo === "SINGLE + GTC" ||
    combo === "SINGLE + GTD" ||
    combo === "SINGLE + POST_ONLY" ||
    combo.startsWith("REALTIME MAKER + POST_ONLY") ||
    combo.startsWith("LLM SUPER AGENT + PAPER") ||
    combo === "SINGLE + FAK STRICT" ||
    combo === "SINGLE + FAK MULTI_LEAD" ||
    combo === "SINGLE + FAK MULTI_CONFIRM"
  );
}

function liveVariant(data = latestStatus) {
  const variant = data?.runtime?.live_trading?.variant;
  return variant && typeof variant === "object" ? variant : null;
}

function livePaperVariants(data = latestStatus) {
  const candidates = [
    data?.runtime?.live_paper_trading?.variant,
    data?.runtime?.live_paper_stop_win_trading?.variant,
  ];
  const seen = new Set();
  return candidates.filter((variant) => {
    if (!variant || typeof variant !== "object") return false;
    const key = String(variant.variant_id || "");
    if (!key || seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

function livePaperVariant(data = latestStatus, variantId = null) {
  const variants = livePaperVariants(data);
  if (!variantId) return variants[0] || null;
  const normalized = String(variantId || "").toUpperCase();
  return variants.find((row) => String(row.variant_id || "").toUpperCase() === normalized) || null;
}

function selectedAccountVariant(data = latestStatus) {
  const selection = parseAccountScope(accountScope);
  if (selection.scope === "live") return liveVariant(data);
  if (selection.scope === "live_paper") return livePaperVariant(data, selection.variantId);
  if (selection.scope !== "experiment") return null;
  return strategyExperimentVariants(data).find((row) => row.variant_id === selection.variantId) || null;
}

function selectedAccountMetrics(data = latestStatus) {
  if (window.ManagedLiveUI?.active(data)) return window.ManagedLiveUI.metrics(data);
  const variant = selectedAccountVariant(data);
  if (variant) return variant.metrics || {};
  if (isCrossingPaperStrategy(accountScope)) return {};
  return data?.metrics || {};
}

function isCrossingPaperStrategy(id) {
  // 两类独立候选共用模拟账户切换和缺失数据保护，禁止回退到主账户。
  return /^(?:experiment:)?MAIN_OPTIMIZED_(?:CROSSING(?:_20)?|CALIBRATED)$/.test(id);
}

function isForecastPaperStrategy(id) {
  return ["FORECAST_PAPER", "FORECAST_EARLY_PAPER", "FORECAST_LIMIT_060_PAPER", "FORECAST_LIMIT_CONTROL_PAPER"].includes(id);
}

function selectedAccountSignal(data = latestStatus) {
  if (window.ManagedLiveUI?.active(data)) return window.ManagedLiveUI.variant(data)?.last_signal || {};
  const variant = selectedAccountVariant(data);
  if (variant?.last_signal && typeof variant.last_signal === "object") return variant.last_signal;
  if (isForecastPaperStrategy(parseAccountScope(accountScope).variantId) || hasSeparatePaperLedger(accountScope)
      || isCrossingPaperStrategy(accountScope)) return {};
  return data?.runtime?.last_signal || {};
}

function accountScopeMeta(data = latestStatus) {
  if (window.ManagedLiveUI?.active(data)) return window.ManagedLiveUI.meta(data);
  const variant = selectedAccountVariant(data);
  if (variant) {
    if (isFirstStrongScope(accountScope)) return {
      label: variant.combo, source: window.FirstStrongPaper.warning || "独立 Paper 账户 · 持仓按含费成本计，净值随官方结算更新",
    };
    if (variant.variant_id === EXIT_SETTLE_ID) return {
      label: variant.combo,
      source: exitSettlePaperError || exitSettlePaper?.reason || "Paper · 延续原候选账户的全部模拟记录",
    };
    if (variant.account_scope === "live_paper" || parseAccountScope(accountScope).scope === "live_paper") {
      return {
        label: variant.combo || variant.variant_id,
        source: `实盘复刻 Paper 隔离账户 · ${variant.variant_id}`,
      };
    }
    if (variant.account_scope === "live" || parseAccountScope(accountScope).scope === "live") {
      return {
        label: variant.combo || variant.variant_id,
        source: `实盘隔离账户 · ${variant.variant_id}`,
      };
    }
    return {
      label: variant.combo || variant.variant_id,
      source: `策略实验隔离账户 · ${variant.variant_id}`,
    };
  }
  return { label: "主账户", source: "主 Paper 账户" };
}

function parseAccountScope(value) {
  const text = String(value || "main");
  if (text.startsWith("experiment:")) {
    return { scope: "experiment", variantId: text.slice("experiment:".length).toUpperCase() };
  }
  if (text === "experiment") {
    return { scope: "experiment_all", variantId: null };
  }
  if (text.startsWith("live:") || text === "live") {
    const variantId = text.includes(":") ? text.slice("live:".length).toUpperCase() : LIVE_REAL_DEFAULT_STRATEGY_ID;
    return { scope: "live", variantId };
  }
  if (text.startsWith("live_paper:") || text === "live_paper") {
    const variantId = text.includes(":") ? text.slice("live_paper:".length).toUpperCase() : "SINGLE_FAK_REAL_PAPER";
    return { scope: "live_paper", variantId };
  }
  return { scope: "main", variantId: null };
}

function isExperimentAggregateScope(value) {
  return parseAccountScope(value).scope === "experiment_all";
}

function isExperimentVariantScope(value) {
  return parseAccountScope(value).scope === "experiment";
}

function isLiveScope(value) {
  return parseAccountScope(value).scope === "live";
}

function isLivePaperScope(value) {
  return parseAccountScope(value).scope === "live_paper";
}

function isMainScope(value) {
  return parseAccountScope(value).scope === "main";
}

function scopeLabel(value) {
  const parsed = parseAccountScope(value);
  if (parsed.scope === "main") return "主账户";
  if (parsed.scope === "experiment_all") return "策略实验";
  if (parsed.scope === "live") return liveStrategyLabel(latestStatus, parsed.variantId);
  if (parsed.scope === "live_paper") return livePaperVariant(latestStatus, parsed.variantId)?.combo || parsed.variantId || "SINGLE_FAK_REAL_PAPER";
  const variant = strategyExperimentVariants().find((row) => row.variant_id === parsed.variantId);
  return variant?.combo || parsed.variantId || "策略实验";
}

function appendScopeParams(params, value) {
  const parsed = parseAccountScope(value);
  if (parsed.scope === "live") {
    params.set("account_scope", "live");
    params.set("variant_id", parsed.variantId);
  } else if (parsed.scope === "live_paper") {
    params.set("account_scope", "live_paper");
    params.set("variant_id", parsed.variantId);
  } else if (parsed.scope === "experiment") {
    params.set("account_scope", "strategy_experiment");
    params.set("variant_id", parsed.variantId);
  } else {
    params.set("account_scope", "main");
  }
  return params;
}

function renderRuntime(runtime) {
  if (window.ManagedLiveUI?.active(latestStatus)) {
    const live = window.ManagedLiveUI.state(latestStatus);
    const market = live.market_data || {};
    const current = market.market && market.market.ends_at > Date.now() / 1000;
    const execution = window.ManagedLiveUI.execution(latestStatus);
    ids.runtime.dataset.state = execution?.state || "loading";
    ids.runtime.textContent = execution?.disconnected ? execution.label : execution ? ({blocked:"实盘暂停开仓",waiting:"实盘等待入场",confirming:"实盘确认订单",ready:"实盘处理入场",off:"实盘新开仓关闭"}[execution.state] || execution.label) : "实盘状态读取中";
    ids.runtime.title = execution?.reason || live.error || "";
    ids.runtime.classList.toggle("error", execution?.state === "blocked");
    ids.runtime.classList.toggle("paused", execution?.state === "off");
    ids.lastTick.textContent = !current ? "等待新的实盘市场" : market.reference_ready && market.reference_verified ? "Paper / 实盘共用行情 · 参考价已校验" : "共用行情 · 等待参考价校验";
    return;
  }
  const hasError = Boolean(runtime.last_error);
  const shared = runtime.market_input_alignment?.enabled;
  const displayedPrice = shared ? runtime.paper_price || {} : priceState;
  const priceAgeMs = displayedPrice.chainlink > 0 && displayedPrice.chainlink_updated_ms > 0
    ? Math.max(0, (shared ? statusServerNowMs() : Date.now()) - displayedPrice.chainlink_updated_ms) : null;
  const paperPaused = Boolean(runtime.paper_trading?.paused);
  const disconnected = statusDeliveryAgeMs() > 15_000;
  const priceWaiting = priceAgeMs === null || priceAgeMs > 5_000;
  ids.runtime.dataset.state = disconnected || hasError ? "blocked" : paperPaused || btcRuntimePaused ? "off" : priceWaiting ? "waiting" : "running";
  ids.runtime.textContent = disconnected ? "页面正在重连" : hasError ? "运行异常" : paperPaused ? "Paper已暂停" : btcRuntimePaused ? "BTC 已暂停"
    : priceAgeMs === null ? "暂无 BTC 报价" : priceWaiting ? "BTC 报价延迟" : "实时运行";
  ids.runtime.title = disconnected ? "页面超过 15 秒未收到新的服务器状态，恢复连接后会自动更新。" : runtime.last_error
    || (paperPaused ? "Paper 自动下单已暂停" : btcRuntimePaused ? "BTC 行情采集已暂停" : priceAgeMs === null ? "尚未收到有效的 Chainlink BTC 参考价"
    : `最近的 Chainlink BTC 参考价来自 ${Math.floor(priceAgeMs / 1000)} 秒前`);
  ids.runtime.classList.toggle("error", disconnected || hasError);
  ids.runtime.classList.toggle("paused", ids.runtime.dataset.state === "off");
  ids.lastTick.textContent = disconnected ? "等待服务器更新" : runtime.last_error || (shared
    ? runtime.market_input_alignment.error || (runtime.market_input_alignment.ready ? "Paper / 实盘共用行情 · 参考价已校验" : "等待参考价校验")
    : `market ${marketWsStatus} · price ${priceWsStatus} · okx ${okxWsStatus} · binance ${binanceMarketWsStatus}`);
  if (ids.paperPauseToggle) {
    ids.paperPauseToggle.textContent = paperPaused ? "恢复 Paper" : "暂停 Paper";
    ids.paperPauseToggle.classList.toggle("is-paused", paperPaused);
    ids.paperPauseToggle.setAttribute("aria-pressed", paperPaused ? "true" : "false");
    ids.paperPauseToggle.title = paperPaused ? "恢复 Paper 自动下单" : "暂停 Paper 自动下单并取消活跃挂单";
  }
}

function renderLivePanel(data = latestStatus) {
  const live = data?.runtime?.live_trading || {};
  const settings = live.settings || data?.settings?.live_trading || {};
  const readiness = live.readiness || settings.readiness || {};
  setLiveStrategyIfIdle(settings, live, { preserveDirty: true });
  if (ids.liveEnabled) ids.liveEnabled.checked = Boolean(settings.enabled ?? live.enabled);
  setCheckboxIfIdle(ids.liveComplianceAck, settings.compliance_acknowledged, { preserveDirty: true });
  setInputIfIdle(ids.liveInitialBalance, settings.initial_balance, { preserveDirty: true });
  setInputIfIdle(ids.liveStakeDollars, settings.stake_dollars, { preserveDirty: true });
  setInputIfIdle(ids.liveMaxOpenTrades, settings.max_open_trades, { preserveDirty: true });
  setInputIfIdle(ids.liveMaxEntryPrice, settings.max_entry_price, { preserveDirty: true });
  setInputIfIdle(ids.liveMaxDailyLoss, settings.max_daily_loss, { preserveDirty: true });
  setInputIfIdle(ids.liveMaxTotalDrawdown, settings.max_total_drawdown, { preserveDirty: true });
  setInputIfIdle(ids.liveRetryCount, settings.retry_count, { preserveDirty: true });
  setInputIfIdle(ids.liveRetryDelayMs, settings.retry_delay_ms, { preserveDirty: true });
  setInputIfIdle(ids.livePaperStopWinTakeProfitPct, settings.paper_stop_win_take_profit_pct ?? 8, { preserveDirty: true });
  setLiveFallbackSourcesIfIdle(settings.fallback_sources || [], { preserveDirty: true });
  updateLiveStrategyUi(settings, live);
  renderLiveStopWinEstimate(settings);
  const enabled = Boolean(settings.enabled ?? live.enabled);
  const ready = Boolean(readiness.ready);
  if (ids.liveStatus) {
    const lastError = live.last_error;
    ids.liveStatus.textContent = enabled
      ? ready ? "实盘开启" : "实盘开启但未就绪"
      : "实盘关闭";
    if (lastError) ids.liveStatus.textContent = `${ids.liveStatus.textContent} · ${lastError}`;
  }
  renderLiveGateStatus(live);
  if (ids.liveReadiness) {
    const errors = Array.isArray(readiness.errors) ? readiness.errors : [];
    const wallet = readiness.wallet || {};
    const walletText = wallet.checked_at
      ? `wallet ${fmtNumberCell(wallet.balance, 4)} / allowance ${fmtNumberCell(wallet.allowance, 4)} / required ${fmtNumberCell(wallet.required_cash, 4)}`
      : "";
    const openOrders = live.open_orders || settings.open_orders || {};
    const openOrdersText = openOrders.ready
      ? `official open ${fmtNumberCell(openOrders.count, 0)}`
      : openOrders.skipped
        ? "official open skipped"
        : (openOrders.errors || []).length
        ? `official open error`
        : "";
    const presence = readiness.credential_presence || {};
    const credentialText = [
      `pk:${presence.private_key ? "yes" : "no"}`,
      `sig:${presence.signature_type ? "yes" : "no"}`,
      `funder:${presence.funder_address ? "yes" : "no"}`,
      `api:${presence.api_creds_complete ? "env" : presence.api_creds_partial ? "partial" : "derive"}`,
    ].join(" ");
    const addresses = readiness.credential_addresses || {};
    const addressText = [
      addresses.signer_address_masked ? `signer:${addresses.signer_address_masked}` : "",
      addresses.funder_address_masked ? `funder:${addresses.funder_address_masked}` : "",
      typeof addresses.signer_matches_funder === "boolean"
        ? `match:${addresses.signer_matches_funder ? "yes" : "no"}`
        : "",
    ].filter(Boolean).join(" ");
    const envFiles = Array.isArray(readiness.env_files) ? readiness.env_files : [];
    const envFileText = envFiles.length
      ? `env ${envFiles.map((item) => item.path || "-").join(",")}`
      : "env none";
    const geo = readiness.geo_check || {};
    const geoText = geo.ready
      ? `geo ${geo.blocked ? "blocked" : "ok"} ${geo.country || "-"}${geo.region ? `/${geo.region}` : ""}`
      : (geo.errors || []).length
        ? "geo error"
        : "";
    const readinessMessage = errors.length
      ? errors.join("；")
      : [
          `SDK ${readiness.sdk || "py_clob_client_v2"} · ${readiness.host || "-"} · chain ${readiness.chain_id || "-"}`,
          credentialText,
          addressText,
          envFileText,
          geoText,
          walletText,
          openOrdersText,
        ].filter(Boolean).join(" · ");
    ids.liveReadiness.textContent = readinessMessage;
    ids.liveReadiness.classList.toggle("ready", ready);
    ids.liveReadiness.classList.toggle("error", !ready);
    appendLiveLog({
      key: "readiness",
      level: ready ? "pass" : errors.length ? "error" : "warn",
      title: ready ? "实盘就绪" : "实盘未就绪",
      message: readinessMessage,
      details: [
        `switch:${enabled ? "ON" : "OFF"}`,
        credentialText,
        addressText,
        envFileText,
        geoText,
        walletText,
        openOrdersText,
        live.last_error ? `runner:${live.last_error}` : "",
      ],
    });
  }
  renderLivePreflightResult();
  renderLiveDoctorResult();
  renderLiveOnceResult();
}

function renderLiveGateStatus(live = {}) {
  if (!ids.liveGateStatus) return;
  if (isLiveCopyInteractionActive("gate")) {
    pendingLiveGateRender = true;
    pendingLiveGateData = live;
    scheduleProtectedLiveCopyFlush();
    return;
  }
  pendingLiveGateRender = false;
  pendingLiveGateData = null;
  const gate = live.gate_status || {};
  const checks = Array.isArray(gate.checks) ? gate.checks : [];
  if (!checks.length) {
    ids.liveGateStatus.innerHTML = `
      <div class="live-gate-summary live-gate-block">
        <div>
          <span>实盘下单条件</span>
          <strong>等待状态</strong>
        </div>
        <small>后端尚未返回条件明细</small>
      </div>
    `;
    return;
  }
  const status = gate.overall_status || "UNKNOWN";
  const statusClass = gateStatusClass(status);
  const blocked = Array.isArray(gate.blocked_checks) ? gate.blocked_checks : checks.filter((row) => row.status === "BLOCK");
  const warnings = Array.isArray(gate.warning_checks) ? gate.warning_checks : checks.filter((row) => row.status === "WARN");
  const primaryKey = gate.primary_blocker || blocked[0]?.key || warnings[0]?.key || "-";
  const primaryMessage = gate.primary_message || blocked[0]?.message || warnings[0]?.message || "全部条件通过";
  const nextAction = gate.next_action || "-";
  const metrics = gate.metrics || {};
  const signal = gate.signal || {};
  const priceSelection = gate.price_selection || {};
  const basisRows = Array.isArray(gate.price_basis) ? gate.price_basis : [];
  const visibleChecks = gateVisibleChecks(checks);
  ids.liveGateStatus.innerHTML = `
    <div class="live-gate-summary ${statusClass}">
      <div>
        <span>实盘下单条件</span>
        <strong>${safe(status)}(${safe(gate.overall_label || gateStatusLabel(status))})</strong>
      </div>
      <div>
        <span>主因</span>
        <strong>${safe(gateCheckName(primaryKey))}</strong>
        <small>${safe(primaryMessage)}</small>
      </div>
      <div>
        <span>下一步</span>
        <strong>${safe(nextAction)}</strong>
      </div>
      <div>
        <span>风控</span>
        <strong>${fmtSignedMoneyCell(metrics.daily_realized_pnl)} / -${fmtNumberCell(metrics.daily_loss_limit, 2)}</strong>
        <small>总 ${fmtSignedMoneyCell(metrics.total_pnl)} / -${fmtNumberCell(metrics.total_drawdown_limit, 2)}</small>
      </div>
      <div>
        <span>信号</span>
        <strong>${safe(signal.side || "-")}</strong>
        <small>${signal.entry_price == null ? "-" : `entry ${fmtNumberCell(signal.entry_price, 4)} · ${fmtSignedBpsCell(signal.move_bps)}`}</small>
      </div>
      <div>
        <span>价格源</span>
        <strong>${safe(priceSelection.selected_source || "-")}</strong>
        <small>${priceSelection.selected_price == null ? safe(priceSelection.message || "-") : `${fmtNumberCell(priceSelection.selected_price, 2)} · ${safe(priceSelection.message || "")}`}</small>
      </div>
    </div>
    <div class="live-gate-checks">
      ${visibleChecks.map((check) => `
        <div class="live-gate-check ${gateCheckClass(check.status)}" title="${safe(check.message || "")}">
          <span>${safe(gateCheckName(check.key))}</span>
          <strong>${safe(check.status || "-")}${gateCheckLabel(check) ? `(${safe(gateCheckLabel(check))})` : ""}</strong>
          <small>${safe(gateCheckMeta(check))}</small>
        </div>
      `).join("")}
    </div>
    ${basisRows.length ? `
      <div class="live-basis-strip">
        ${basisRows.map((row) => `
          <div class="live-basis-item ${row.ready ? "ready" : row.selected ? "warn" : ""}">
            <span>${safe(String(row.source || "").toUpperCase())}${row.selected ? ` · 已选 · ${row.ready ? "可用" : "不可用"}` : ""}</span>
            <strong>${row.median_bps == null ? "-" : fmtSignedBpsCell(row.median_bps)}</strong>
            <small>样本 ${safe(row.samples ?? 0)} · 现价 ${row.price == null ? "-" : fmtNumberCell(row.price, 2)} · 校正 ${row.adjusted_price == null ? "-" : fmtNumberCell(row.adjusted_price, 2)} · 差 ${row.basis_usd == null ? "-" : fmtSignedMoneyCell(row.basis_usd)} · ${safe(row.reason || "")}</small>
          </div>
        `).join("")}
      </div>
    ` : ""}
  `;
  appendLiveLog({
    key: "live-gate",
    level: gateLogLevel(status),
    title: `实盘条件 ${status}`,
    message: primaryMessage,
    details: [
      `primary:${primaryKey}`,
      `next:${nextAction}`,
      `blocked:${blocked.map((row) => row.key).join(", ") || "-"}`,
      `warn:${warnings.map((row) => row.key).join(", ") || "-"}`,
    ],
    at_ms: gate.checked_at ? gate.checked_at * 1000 : null,
  });
}

function gateVisibleChecks(checks) {
  const priority = [
    "enabled", "signal", "daily_loss", "total_drawdown", "max_open_trades",
    "pending_entry_order", "duplicate_direction", "quote_freshness", "price_source",
    "software_cash", "collateral_wallet", "official_open_orders_clear",
    "credentials", "geo_access", "target_price", "orderbook_depth", "min_order_size",
  ];
  const byKey = new Map(checks.map((row) => [row.key, row]));
  const ordered = priority.map((key) => byKey.get(key)).filter(Boolean);
  const rest = checks.filter((row) => !priority.includes(row.key));
  return ordered.concat(rest).slice(0, 18);
}

function gateStatusClass(status) {
  const raw = String(status || "").toUpperCase();
  if (raw === "READY") return "live-gate-pass";
  if (raw === "READY_WITH_WARN" || raw === "WAIT_SIGNAL" || raw === "WARN" || raw === "DISABLED") return "live-gate-warn";
  return "live-gate-block";
}

function gateLogLevel(status) {
  const raw = String(status || "").toUpperCase();
  if (raw === "READY") return "pass";
  if (raw === "READY_WITH_WARN" || raw === "WAIT_SIGNAL" || raw === "WARN" || raw === "DISABLED") return "warn";
  return "error";
}

function gateStatusLabel(status) {
  const labels = {
    READY: "可下单",
    READY_WITH_WARN: "可下单但有警告",
    WAIT_SIGNAL: "等待信号",
    DISABLED: "实盘关闭",
    BLOCKED: "已阻断",
    WARN: "有警告",
  };
  return labels[String(status || "").toUpperCase()] || "未知";
}

function gateCheckClass(status) {
  const raw = String(status || "").toUpperCase();
  if (raw === "PASS") return "pass";
  if (raw === "WARN") return "warn";
  return "block";
}

function gateCheckLabel(check) {
  const labels = { PASS: "通过", WARN: "警告", BLOCK: "阻断" };
  return labels[String(check?.status || "").toUpperCase()] || "";
}

function gateCheckName(key) {
  const names = {
    runtime: "运行时",
    enabled: "实盘开关",
    process_lock: "进程锁",
    compliance_acknowledged: "风险确认",
    geo_access: "地区检查",
    credentials: "凭证/SDK",
    market: "当前市场",
    target_price: "目标价",
    signal: "策略信号",
    price_source: "价格源",
    daily_loss: "日亏停止",
    total_drawdown: "总回撤停止",
    max_open_trades: "最大持仓",
    duplicate_direction: "同向持仓",
    pending_entry_order: "待确认买入",
    software_cash: "隔离资金",
    quote_freshness: "盘口新鲜度",
    max_entry_price: "最高买价",
    min_order_size: "最小订单",
    orderbook_depth: "盘口深度",
    official_open_orders_clear: "官方挂单",
    collateral_wallet: "余额/授权",
  };
  return names[String(key || "")] || String(key || "-");
}

function gateCheckMeta(check) {
  const parts = [];
  if (check.current !== null && check.current !== undefined && check.current !== "") parts.push(`当前 ${check.current}`);
  if (check.threshold !== null && check.threshold !== undefined && check.threshold !== "") parts.push(`阈值 ${check.threshold}`);
  if (check.required !== null && check.required !== undefined && check.required !== "") parts.push(`要求 ${check.required}`);
  if (check.age_ms !== null && check.age_ms !== undefined) parts.push(`age ${fmtNumberCell(check.age_ms, 0)}ms`);
  return parts.join(" · ") || check.message || "-";
}

function renderLivePreflightResult() {
  if (!ids.livePreflightResult) return;
  ids.livePreflightResult.hidden = true;
  ids.livePreflightResult.innerHTML = "";
  if (!livePreflight) {
    return;
  }
  const checks = Array.isArray(livePreflight.checks) ? livePreflight.checks : [];
  const blocked = Array.isArray(livePreflight.blocked_checks)
    ? livePreflight.blocked_checks
    : checks.filter((check) => check.status !== "PASS");
  const statusText = livePreflight.can_place_next_order
    ? "可真实下单"
    : livePreflight.arming_ready
      ? "可开启实盘"
      : "不可下单";
  const signal = livePreflight.signal || {};
  const entry = livePreflight.entry || {};
  const softwareAccount = livePreflight.software_account || {};
  const stakeSource = softwareAccount.stake_locked_to_current_market ? "当前市场锁定" : "配置";
  appendLiveLog({
    key: "preflight",
    level: livePreflight.can_place_next_order ? "pass" : livePreflight.arming_ready ? "warn" : "error",
    title: `预检 ${statusText}`,
    message: blocked.length
      ? blocked.map((check) => check.message || check.key).filter(Boolean).join("；")
      : "全部检查通过",
    details: [
      `time:${fmtTime(livePreflight.checked_at)}`,
      `signal:${signal.side || "-"} budget:${fmtNumberCell(entry.stake ?? softwareAccount.stake, 4)} source:${stakeSource}`,
      checks.map((check) => `${check.key}:${check.status}`).join(" · "),
    ],
  });
}

function renderLiveDoctorResult() {
  if (!ids.liveDoctorResult) return;
  ids.liveDoctorResult.hidden = true;
  ids.liveDoctorResult.innerHTML = "";
  if (!liveDoctor) {
    updateLiveOnceButtonState();
    return;
  }
  const status = liveDoctor.status || "UNKNOWN";
  const fatal = Array.isArray(liveDoctor.fatal_one_shot_blockers) ? liveDoctor.fatal_one_shot_blockers : [];
  const waitable = Array.isArray(liveDoctor.waitable_one_shot_blockers) ? liveDoctor.waitable_one_shot_blockers : [];
  const actions = Array.isArray(liveDoctor.next_actions) ? liveDoctor.next_actions : [];
  const firstOrder = liveDoctor.first_order || {};
  const stakeRequirement = firstOrder.stake_requirement || {};
  const credentials = liveDoctor.credential_setup || {};
  const sdkStatus = liveDoctor.sdk_status || {};
  const missingCredentials = Array.isArray(credentials.missing_required_keys) ? credentials.missing_required_keys : [];
  const emptyKeys = Array.isArray(credentials.empty_keys) ? credentials.empty_keys : [];
  const command = firstOrder.recommended_cli || "";
  const statusClass = status === "BLOCKED" ? "block" : status === "READY_FOR_LIVE_LOOP" ? "pass" : "warn";
  const sdkClass = sdkStatus.compatible === false ? "block" : sdkStatus.compatible === true ? "pass" : "warn";
  const sdkLabel = sdkStatus.package || liveDoctor.sdk || "SDK";
  const sdkVersion = liveDoctor.sdk_version || sdkStatus.version || "-";
  appendLiveLog({
    key: "doctor",
    level: status === "BLOCKED" ? "error" : status === "READY_FOR_LIVE_LOOP" ? "pass" : "warn",
    title: `首单检查 ${status}`,
    message: fatal.length || waitable.length
      ? `${fatal.length ? `fatal ${fatal.join(", ")}` : ""}${fatal.length && waitable.length ? " · " : ""}${waitable.length ? `wait ${waitable.join(", ")}` : ""}`
      : "one-shot 阻断为空",
    details: [
      `one-shot:${liveDoctor.ready_for_one_shot_now ? "now" : liveDoctor.can_wait_for_one_shot ? "wait" : "blocked"}`,
      `SDK:${sdkLabel} ${sdkVersion} ${sdkClass}`,
      missingCredentials.length ? `缺凭证:${missingCredentials.join(", ")}` : "",
      emptyKeys.length ? `空凭证:${emptyKeys.slice(0, 4).join(", ")}${emptyKeys.length > 4 ? "..." : ""}` : "",
      stakeRequirement.min_order_size !== undefined && stakeRequirement.min_order_size !== null
        ? `stake:${fmtNumberCell(stakeRequirement.stake_dollars, 2)} min:${fmtNumberCell(stakeRequirement.min_order_size, 2)} shortfall:${fmtNumberCell(stakeRequirement.shortfall, 2)}`
        : "",
      credentials.next_step || "",
      ...actions.slice(0, 4).map((row) => `${row.key || "-"}: ${row.action || ""}`),
    ],
    code: command,
  });
  updateLiveOnceButtonState();
}

function updateLiveOnceButtonState() {
  if (!ids.liveOnce) return;
  const fatal = Array.isArray(liveDoctor?.fatal_one_shot_blockers) ? liveDoctor.fatal_one_shot_blockers : [];
  const canRun = Boolean(liveDoctor && (liveDoctor.ready_for_one_shot_now || liveDoctor.can_wait_for_one_shot));
  const running = liveOnce?.local_status === "RUNNING";
  ids.liveOnce.disabled = running || !canRun || fatal.length > 0;
}

function renderLiveOnceResult() {
  if (!ids.liveOnceResult) return;
  ids.liveOnceResult.hidden = true;
  ids.liveOnceResult.innerHTML = "";
  if (!liveOnce) {
    updateLiveOnceButtonState();
    return;
  }
  const status = liveOnce.local_status || (liveOnce.submitted ? "SUBMITTED" : liveOnce.blocked ? "BLOCKED" : "READY");
  const statusClass = liveOnce.submitted ? "pass" : liveOnce.blocked || liveOnce.error ? "block" : "warn";
  const fatal = Array.isArray(liveOnce.fatal_blocked_keys) ? liveOnce.fatal_blocked_keys : [];
  const waitable = Array.isArray(liveOnce.waitable_blocked_keys) ? liveOnce.waitable_blocked_keys : [];
  const blocked = Array.isArray(liveOnce.blocked_keys) ? liveOnce.blocked_keys : [];
  const evidence = liveOnce.evidence || {};
  const evidenceOrder = evidence.order || {};
  const lastOrder = liveOnce.last_order || {};
  const reconcile = liveOnce.reconcile || {};
  const audit = liveOnce.audit || {};
  const orderId = lastOrder.order_id || lastOrder.external_order_id || reconcile.external_order_id || evidenceOrder.external_order_id || null;
  const localStatus = evidenceOrder.status || lastOrder.status || reconcile.local_status || null;
  const errors = [
    liveOnce.error,
    ...(Array.isArray(liveOnce.errors) ? liveOnce.errors : []),
  ].filter(Boolean);
  appendLiveLog({
    key: "live-once",
    level: liveOnce.submitted ? "pass" : liveOnce.blocked || liveOnce.error ? "error" : "warn",
    title: `one-shot 首单 ${status}`,
    message: errors.length ? errors.join("；") : liveOnce.message || (orderId ? `官方订单 id ${orderId}` : ""),
    details: [
      liveOnce.checked_at ? `time:${fmtTime(liveOnce.checked_at)}` : "",
      orderId ? `official_order:${orderId}` : "",
      localStatus ? `local_status:${localStatus}` : "",
      blocked.length ? `blocked:${blocked.join(", ")}` : "",
      fatal.length ? `fatal:${fatal.join(", ")}` : "",
      waitable.length ? `wait:${waitable.join(", ")}` : "",
      audit.path ? `audit:${audit.path}` : "",
    ],
  });
  updateLiveOnceButtonState();
}

function setInputIfIdle(input, value, { preserveDirty = false } = {}) {
  if (!input || document.activeElement === input) return;
  if (value === undefined || value === null) return;
  const nextValue = String(value);
  input.dataset.serverValue = nextValue;
  const key = liveSettingsFieldKey(input);
  if (preserveDirty && key && liveSettingsDirtyFields.has(key)) return;
  input.value = nextValue;
  if (key) liveSettingsDirtyFields.delete(key);
  syncLiveSaveDirtyState();
}

function setCheckboxIfIdle(input, checked, { preserveDirty = false } = {}) {
  if (!input || document.activeElement === input) return;
  const nextChecked = Boolean(checked);
  input.dataset.serverValue = String(nextChecked);
  const key = liveSettingsFieldKey(input);
  if (preserveDirty && key && liveSettingsDirtyFields.has(key)) return;
  input.checked = nextChecked;
  if (key) liveSettingsDirtyFields.delete(key);
  syncLiveSaveDirtyState();
}

function setLiveFallbackSourcesIfIdle(sources = [], { preserveDirty = false } = {}) {
  const selected = new Set(Array.isArray(sources) ? sources.map((item) => String(item).toLowerCase()) : []);
  for (const input of ids.liveFallbackSources || []) {
    setCheckboxIfIdle(input, selected.has(String(input.dataset.liveFallbackSource || "").toLowerCase()), { preserveDirty });
  }
}

function renderStrategyExperiments(runtime = {}) {
  if (!ids.strategyExperiments) return;
  const managedMode = Boolean(window.ManagedLiveUI?.active(latestStatus));
  const assetHeading = ids.strategyExperiments.closest("table")?.querySelectorAll("thead th")[2];
  if (assetHeading) assetHeading.textContent = managedMode ? "本策略持仓市值" : "账面资产";
  if (managedMode) {
    const count = window.ManagedLiveUI.state(latestStatus).variants?.length ?? 0;
    ids.strategyExperimentMeta.textContent = `${count} 个策略 · 实盘独立核算`;
    ids.strategyExperimentSummary.textContent = "钱包余额共享 · 这里只展示当前程序确认的实盘记录";
    ids.strategyExperiments.innerHTML = window.ManagedLiveUI.rows(latestStatus);
    return;
  }
  const experiments = runtime.strategy_experiments || {};
  const variants = strategyExperimentVariants(latestStatus);
  const main = { variant_id: "MAIN", combo: "主账户", role: "保留原策略与历史账本",
    metrics: latestStatus?.metrics || {}, recent_trades_summary: {
      settled_count: latestStatus?.metrics?.settled_trades, win_rate: latestStatus?.metrics?.win_rate },
    last_signal: runtime.last_signal || {}, last_error: runtime.last_error };
  const rows = [main, ...variants];
  ids.strategyExperimentMeta.textContent = `${rows.length} 个 Paper 账户 · 模拟交易`;
  ids.strategyExperimentSummary.textContent = runtime.paper_execution?.enabled
    ? "各账户使用独立模拟钱包，金额和风控见「真实执行模拟」"
    : "各账户独立核算";

  const accounts = new Map((runtime.paper_execution?.accounts || []).map(account => [account.strategy_id, account]));
  ids.strategyExperiments.innerHTML = rows.map(row => renderExperimentRow(row, accounts.get(row.variant_id))).join("");
}

function crossingBudgetReason(stats, rules) {
  if (!stats?.budget_blocked) return "";
  const at = toNumber(stats.budget_ready_at);
  const time = at == null ? "" : new Date(at * 1000).toLocaleString("zh-CN", {
    timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit",
    minute: "2-digit", second: "2-digit", hour12: false,
  });
  const resume = time ? `，预计 ${time}（北京）额度恢复` : "";
  return `24 小时亏损额度剩 ${fmtMoneyCell(stats.loss_remaining)}，不足每笔 ${fmtMoneyCell(rules.stake_dollars)}${resume}`;
}

function calibratedPaperCard(account, variant) {
  const s = account.calibration || {}, latest = s.latest, rules = account.rules || {};
  const metrics = variant?.metrics || {}, pending = (account.pending || []).length;
  const count = value => fmtNumberCell(value, 0);
  const pct = value => toNumber(value) == null ? "待校准" : fmtPctCell(value * 100);
  const points = value => toNumber(value) == null ? "待采样" : (value > 0 ? "+" : "") + fmtNumberCell(value * 100, 2) + "¢";
  const complete = [s.brier, s.base_brier, s.market_brier].every(value => toNumber(value) != null);
  const comparison = s.validation < s.min_validation || !complete
    ? "验证样本积累中"
    : s.brier < Math.min(s.base_brier, s.market_brier) ? "校准误差低于两项基准" : "尚未同时优于两项基准";
  const marks = (s.marks || []).map(m =>
    `${count(m.seconds)} 秒 ${points(m.clv)}（${count(m.samples)} 笔）`).join(" · ");
  const reason = variant?.last_error || variant?.independent_runtime?.settlement_error ||
    (pending ? "模拟订单传输或确认中" : account.last_event?.message || "等待新行情");
  return `<div class="managed-strategy-card paper-execution-account" data-state="${pending ? "confirming" : "ready"}">
    <div class="managed-strategy-title"><strong>${safe(variant?.combo || account.name)}</strong><span>仅模拟</span></div>
    <p>本金 ${fmtMoneyCell(metrics.initial_balance)} · 每笔含费最多 ${fmtMoneyCell(rules.stake_dollars)} · 最多 ${count(rules.max_open_trades)} 仓</p>
    <small>24 小时亏损额度 ${fmtMoneyCell(rules.max_daily_loss)} · 现金 ${fmtMoneyCell(metrics.cash_balance)} · 已实现 ${fmtSignedMoneyCell(metrics.realized_pnl)}</small>
    <p class="paper-execution-reason">${safe(reason)}</p>
    <small>首个信号 ${count(s.observed)} 场 · 训练组已结 ${count(s.training)} 场（至少 ${count(s.min_training)}）</small>
    ${latest ? `<small>最近首报 ${latest.side === "Up" ? "看涨" : "看跌"} · 原分数 ${pct(latest.score)} · 校准 ${pct(latest.probability)} · 盘口 ${pct(latest.midpoint)}</small>` : ""}
    <p>独立验证 ${count(s.validation)} 场 · ${comparison}</p>
    ${complete ? `<small>Brier 越低越好 · 校准 ${fmtNumberCell(s.brier)} · 原始 ${fmtNumberCell(s.base_brier)} · 盘口 ${fmtNumberCell(s.market_brier)}</small>
    <small>平均校准概率 ${pct(s.mean_probability)} · 实际命中 ${pct(s.hit_rate)} · 验证组成交已结 ${count(s.validation_fills)} 笔 ${s.validation_fills ? fmtSignedMoneyCell(s.validation_net) : ""}</small>`
    : `<small>校准后按官方结果评分，满 ${count(s.min_validation)} 场再比较。验证组不参与训练。</small>`}
    <small>成交后 CLV · 每份中间价相对成交均价的变化</small>
    <small>${marks || "等待首次模拟成交"}</small>
    <button class="table-action" type="button" data-crossing-account="${safe(account.strategy_id)}">查看模拟账户</button></div>`;
}

function crossingPaperCard(account, variant) {
  const metrics = variant?.metrics || {}, rules = account.rules || {};
  const stats = account.crossing || variant?.paper_execution?.crossing || {};
  const filled = stats.filled || {}, filtered = stats.filtered || {};
  const count = value => fmtNumberCell(value, 0);
  // 方向命中只看已官方结算的成交市场，同一市场只计算一次。
  const hitRate = filled.settled > 0 && toNumber(filled.correct) != null
    ? fmtPctCell(100 * filled.correct / filled.settled)
    : filled.settled === 0 ? "待首场结算" : "待读取";
  const coverage = toNumber(stats.coverage);
  const confirmed = account.counts ? Number(account.counts.FILLED || 0) + Number(account.counts.PARTIAL || 0) : null;
  return `<div class="managed-strategy-card paper-execution-account">
    <div class="managed-strategy-title"><strong>${safe(variant?.combo || account.name)}</strong><span>独立模拟</span></div>
    <p>初始本金 ${fmtMoneyCell(metrics.initial_balance)} · 每笔最多 ${fmtMoneyCell(rules.stake_dollars)}（含费）</p>
    <p>最多同时持仓 ${count(rules.max_open_trades)} 笔 · 滚动 24 小时亏损额度 ${fmtMoneyCell(rules.max_daily_loss)}</p>
    <small>近 24 小时已实现净盈亏 ${fmtSignedMoneyCell(stats.rolling_pnl)} · 剩余亏损额度 ${fmtMoneyCell(stats.loss_remaining)}</small>
    ${stats.budget_blocked ? `<p class="paper-execution-reason">${safe(crossingBudgetReason(stats, rules))}</p>` : ""}
    <small>现金余额 ${fmtMoneyCell(metrics.cash_balance)} · 当前持仓 ${count(metrics.open_trades)} 笔 · 持仓成本 ${fmtMoneyCell(metrics.open_risk)}</small>
    <small>成交 ${count(confirmed)} 笔 · 扣费已实现净盈亏 ${fmtSignedMoneyCell(metrics.realized_pnl)}</small>
    <small>成交方向命中率 ${hitRate} · 正确 ${count(filled.correct)} · 错误 ${count(filled.wrong)} · 待结算 ${count(filled.pending)} 场</small>
    <small>过滤信号的原方向 · 正确 ${count(filtered.correct)} · 错误 ${count(filtered.wrong)} · 待结算 ${count(filtered.pending)} 场</small>
    <small>成交覆盖率 ${fmtPctCell(coverage == null ? null : coverage * 100)}（成交 ${count(filled.markets)} / 原信号 ${count(stats.base?.markets)} 场）· 通过方向筛选 ${count(stats.passed?.markets)} 场</small>
    <small>剔除最佳盈利日后的净盈亏 ${fmtSignedMoneyCell(stats.net_without_best_day)} · 共 ${count(stats.settlement_days)} 个结算日（北京）</small>
    <p class="paper-execution-reason">${safe(account.last_event?.message || "等待首次执行检查")}</p>
    <button class="table-action" type="button" data-crossing-account="${safe(account.strategy_id)}">查看模拟账户</button></div>`;
}

function renderPaperExecution(runtime = {}) {
  const panel = document.getElementById("paper-execution-panel");
  if (!panel) return;
  const data = runtime.paper_execution;
  panel.hidden = !data?.enabled || Boolean(window.ManagedLiveUI?.active(latestStatus));
  if (panel.hidden) return;
  const accounts = data.accounts || [], policy = accounts[0]?.policy || {};
  document.getElementById("paper-execution-version").textContent = "策略规则不变 · 模拟成交";
  document.getElementById("paper-execution-policy").textContent =
    `提交后至少 ${policy.arrival_floor_seconds || 1} 秒按新盘口撮合，使用 ${Math.round((policy.depth_fraction || .5) * 100)}% 可见深度。确认等待约 ${Number(policy.confirmation_seconds || 12).toFixed(1)} 秒，资金在确认后可复用。`;
  const original = exitSettlePaper?.variant;
  const counts = original?.order_counts || {};
  const originalCard = original ? `<div class="managed-strategy-card paper-execution-account">
    <div class="managed-strategy-title"><strong>${safe(original.combo)}</strong><span>Paper · 原候选账本</span></div>
    <p>每笔 ${fmtMoneyCell(original.stake_dollars)} · 持有到官方结算</p>
    <p class="paper-execution-reason">${safe(exitSettlePaperError || original.last_signal?.reason || "等待入场")}</p>
    <small>已成交 ${Number(counts.FILLED || 0) + Number(counts.PARTIAL || 0)} 笔 · 未成交 ${Number(counts.CANCELLED || 0)} 笔 · 待确认 ${Number(counts.PENDING || 0)} 笔</small>
    <small>持仓成本 ${fmtMoneyCell(original.metrics?.open_risk)} · 累计手续费 ${fmtMoneyCell(original.metrics?.fees)}</small>
    <small>开始于 ${fmtDateTimeCell(original.start_at)}</small></div>` : "";
  document.getElementById("paper-execution-accounts").innerHTML = accounts.map(a => {
    if (isCrossingPaperStrategy(a.strategy_id)) {
      const variant = runtime.strategy_experiments?.variants?.find(row => row.variant_id === a.strategy_id);
      return a.strategy_id === "MAIN_OPTIMIZED_CALIBRATED" ? calibratedPaperCard(a, variant) : crossingPaperCard(a, variant);
    }
    const r = a.rules || {}, c = a.counts || {}, event = a.last_event || {};
    const pending = (a.pending || []).length;
    const state = pending ? "confirming" : /WAIT|LIMIT/.test(event.code || "") ? "waiting" : "ready";
    return `<div class="managed-strategy-card paper-execution-account" data-state="${state}">
      <div class="managed-strategy-title"><strong>${safe(a.name)}</strong><span>${isForecastPaperStrategy(a.strategy_id) ? "仅 Paper · 独立风控" : "Paper"}</span></div>
      <p>每笔 ${fmtMoneyCell(r.stake_dollars)} · 上限 ${safe(r.max_open_trades)} 笔 · 24h 亏损限额 ${Number(r.max_daily_loss) ? fmtMoneyCell(r.max_daily_loss) : "关闭"}</p>
      <p class="paper-execution-reason">${safe(pending ? "模拟订单传输 / 确认中，资金和份额保持占用" : event.message || "等待检查")}</p>
      <small>成交 ${Number(c.FILLED || 0) + Number(c.PARTIAL || 0)} 笔（部分 ${Number(c.PARTIAL || 0)}） · 未成交 ${Number(c.CANCELED || 0)} · 待确认 ${pending}</small>
      <small>已结算待领取 ${fmtMoneyCell(a.pending_settlement_cash || 0)}</small>
      <small>本轮开始 ${a.started_at ? new Date(a.started_at * 1000).toLocaleString("zh-CN") : "—"}</small>
    </div>`;
  }).join("") + originalCard;
  document.getElementById("paper-execution-limitations").textContent =
    `确认等待参考 ${policy.confirmation_samples || 0} 笔历史实盘的第 90 百分位；样本不足时采用 12 秒估计。传输延迟参考当前只读请求耗时、至少 1 秒，不是实测下单延迟。官方结算后另模拟 ${policy.redemption_seconds || 60} 秒领取等待。${data.limitations || ""}`;
  const events = accounts.flatMap(a => (a.events || []).map(e => ({...e, name:a.name}))).sort((a,b) => b.at-a.at).slice(0,20);
  document.getElementById("paper-execution-events").innerHTML = events.length
    ? events.map(e => `<li><time>${new Date(e.at*1000).toLocaleTimeString("zh-CN")}</time> ${safe(e.name)} · ${safe(e.message)}</li>`).join("")
    : "<li>等待首次执行检查</li>";
}

function experimentSummaryItem(label, value) {
  return `<span><b>${safe(label)}</b>${safe(value)}</span>`;
}

function sampleVariantId(version = selectedSampleVersion) {
  const normalized = SAMPLE_VERSION_KEYS.includes(String(version || "").toUpperCase())
    ? String(version || "").toUpperCase()
    : SAMPLE_DEFAULT_VERSION;
  return SAMPLE_VERSION_VARIANT_IDS[normalized] || SAMPLE_VERSION_VARIANT_IDS[SAMPLE_DEFAULT_VERSION];
}

function sampleProgressVariant(runtime = {}, version = selectedSampleVersion) {
  const source = runtime || {};
  const variants = Array.isArray(source.strategy_experiments?.variants) ? source.strategy_experiments.variants : [];
  // 样本页必须固定读取统一样本池，再按版本字段过滤，避免 V12 等独立诊断组合样本太少导致口径漂移。
  const unifiedVariant = variants.find((row) => row?.variant_id === SAMPLE_DIAGNOSTIC_SOURCE_VARIANT_ID);
  if (unifiedVariant) return unifiedVariant;
  const normalized = SAMPLE_VERSION_KEYS.includes(String(version || "").toUpperCase())
    ? String(version || "").toUpperCase()
    : SAMPLE_DEFAULT_VERSION;
  const fallbackVariantId = SAMPLE_VERSION_FALLBACK_VARIANT_IDS[normalized];
  return variants.find((row) => row?.variant_id === fallbackVariantId) || null;
}

function loadSampleVersion() {
  try {
    const stored = window.localStorage.getItem(SAMPLE_VERSION_STORAGE_KEY);
    if (SAMPLE_VERSION_KEYS.includes(stored)) return stored;
  } catch (error) {
    return SAMPLE_DEFAULT_VERSION;
  }
  return SAMPLE_DEFAULT_VERSION;
}

function samplePageActive() {
  return document.body?.dataset?.page === "samples";
}

function resetSampleRecentState(version = selectedSampleVersion) {
  const normalized = SAMPLE_VERSION_KEYS.includes(String(version || "").toUpperCase())
    ? String(version || "").toUpperCase()
    : SAMPLE_DEFAULT_VERSION;
  sampleRecentPage = 1;
  sampleRecentRows = [];
  sampleRecentMeta = {
    version: normalized,
    limit: SAMPLE_RECENT_PAGE_SIZE,
    offset: 0,
    loaded: 0,
    total: 0,
    has_more: false,
    total_pages: 0,
  };
  sampleRecentRequestId += 1;
  lastSampleProgressRenderKey = "";
}

function sampleRecentTotalPages(meta = sampleRecentMeta) {
  const total = Math.max(0, Number(meta?.total) || 0);
  const limit = Math.max(1, Number(meta?.limit) || SAMPLE_RECENT_PAGE_SIZE);
  return total > 0 ? Math.ceil(total / limit) : 0;
}

async function loadSampleCandidates(options = {}) {
  if (sampleRecentLoading) return;
  const localOnly = Boolean(options.localOnly);
  const requestVersion = SAMPLE_VERSION_KEYS.includes(String(selectedSampleVersion || "").toUpperCase())
    ? String(selectedSampleVersion || "").toUpperCase()
    : SAMPLE_DEFAULT_VERSION;
  const requestPage = Math.max(1, Number(sampleRecentPage) || 1);
  const requestOffset = (requestPage - 1) * SAMPLE_RECENT_PAGE_SIZE;
  const requestId = sampleRecentRequestId + 1;
  sampleRecentRequestId = requestId;
  sampleRecentLoading = true;
  if (options.renderLoading !== false) {
    if (localOnly) {
      renderSampleRecentPanelFromStatus({ autoLoad: false });
    } else {
      lastSampleProgressRenderKey = "";
      renderSampleProgress(latestStatus?.runtime || {}, { force: true });
    }
  }
  try {
    const params = new URLSearchParams({
      version: requestVersion,
      limit: String(SAMPLE_RECENT_PAGE_SIZE),
      offset: String(requestOffset),
    });
    const res = await fetch(`/api/aggressive-edge-sample-candidates?${params.toString()}`);
    if (!res.ok) throw new Error(`sample candidates HTTP ${res.status}`);
    const payload = await res.json();
    if (requestId !== sampleRecentRequestId || requestVersion !== selectedSampleVersion) return;
    const meta = payload.meta || {};
    const total = Math.max(0, Number(meta.total) || 0);
    const totalPages = total > 0 ? Math.ceil(total / SAMPLE_RECENT_PAGE_SIZE) : 0;
    if (totalPages > 0 && requestPage > totalPages) {
      sampleRecentLoading = false;
      sampleRecentPage = totalPages;
      await loadSampleCandidates({ renderLoading: false, localOnly });
      return;
    }
    sampleRecentRows = Array.isArray(payload.candidates) ? payload.candidates : [];
    sampleRecentMeta = {
      version: String(meta.version || requestVersion).toUpperCase(),
      limit: Number(meta.limit || SAMPLE_RECENT_PAGE_SIZE),
      offset: Number(meta.offset || requestOffset),
      loaded: Number(meta.loaded || sampleRecentRows.length),
      total,
      has_more: Boolean(meta.has_more),
      total_pages: Number(meta.total_pages || totalPages),
    };
  } finally {
    if (requestId === sampleRecentRequestId) {
      sampleRecentLoading = false;
      if (localOnly) {
        renderSampleRecentPanelFromStatus({ autoLoad: false });
      } else {
        lastSampleProgressRenderKey = "";
        renderSampleProgress(latestStatus?.runtime || {}, { force: true });
      }
    }
  }
}

function setSampleVersion(version) {
  const next = SAMPLE_VERSION_KEYS.includes(String(version || "").toUpperCase())
    ? String(version || "").toUpperCase()
    : SAMPLE_DEFAULT_VERSION;
  selectedSampleVersion = next;
  if (ids.sampleVersion && ids.sampleVersion.value !== next) ids.sampleVersion.value = next;
  try {
    window.localStorage.setItem(SAMPLE_VERSION_STORAGE_KEY, next);
  } catch (error) {
    // localStorage 不可用时只保留当前页面状态。
  }
  resetSampleRecentState(next);
  renderSampleProgress(latestStatus?.runtime || {}, { force: true });
  if (samplePageActive()) loadSampleCandidates({ renderLoading: true }).catch(showError);
}

function sampleVersionSummary(summary = {}, version = selectedSampleVersion) {
  const normalized = SAMPLE_VERSION_KEYS.includes(String(version || "").toUpperCase())
    ? String(version || "").toUpperCase()
    : SAMPLE_DEFAULT_VERSION;
  const rows = Array.isArray(summary.diagnostic_version_summaries)
    ? summary.diagnostic_version_summaries
    : [];
  const found = rows.find((row) => String(row?.version || "").toUpperCase() === normalized);
  if (found) return found;
  const prefix = normalized.toLowerCase();
  const total = toNumber(summary[`${prefix}_would_trade_count`]) || 0;
  const settled = toNumber(summary[`${prefix}_would_trade_settled_count`]) || 0;
  return {
    version: normalized,
    would_trade_count: total,
    settled_count: settled,
    unsettled_count: Math.max(0, total - settled),
    win_count: toNumber(summary[`${prefix}_would_win_count`]) || 0,
    loss_count: toNumber(summary[`${prefix}_would_loss_count`]) || 0,
    raw_would_trade_count: summary[`raw_${prefix}_would_trade_count`] || total,
    raw_settled_count: summary[`raw_${prefix}_would_trade_settled_count`] || settled,
    rtds_abnormal_excluded_count: summary[`${prefix}_rtds_abnormal_excluded_count`] || 0,
    rtds_abnormal_settled_excluded_count: summary[`${prefix}_rtds_abnormal_settled_excluded_count`] || 0,
    win_rate_pct: summary[`${prefix}_would_win_rate_pct`],
    simulated_roi_pct: summary[`${prefix}_simulated_roi_pct`],
    direction_stats: summary[`${prefix}_direction_stats`] || [],
    bucket_stats: summary[`${prefix}_bucket_stats`] || [],
    recent_samples: summary[`recent_${prefix}_samples`] || [],
  };
}

function sampleProgressRenderKey(runtime = {}) {
  const source = runtime || {};
  const variant = sampleProgressVariant(source, selectedSampleVersion);
  const summary = variant?.aggressive_edge_v2_shadow_summary || {};
  const selected = sampleVersionSummary(summary);
  return JSON.stringify({
    variant_id: variant?.variant_id || "",
    selected_version: selectedSampleVersion,
    total: summary.total_count || 0,
    raw_total: summary.raw_total_count || summary.total_count || 0,
    rtds_abnormal_excluded: summary.rtds_abnormal_excluded_count || 0,
    settled: summary.settled_count || 0,
    raw_settled: summary.raw_settled_count || summary.settled_count || 0,
    base_settled: summary.base_would_trade_settled_count || 0,
    base_win_rate: summary.base_would_win_rate_pct,
    version_summary: selected,
    available: summary.diagnostic_version_summaries || [],
  });
}

function sampleRecentContext(runtime = {}) {
  const variant = sampleProgressVariant(runtime || {}, selectedSampleVersion);
  const summary = variant?.aggressive_edge_v2_shadow_summary || {};
  const selected = sampleVersionSummary(summary);
  const versionLabel = selected.version || selectedSampleVersion;
  const versionTotal = toNumber(selected.would_trade_count) || 0;
  return { selected, versionLabel, versionTotal };
}

function renderSampleRecentPanelFromStatus(options = {}) {
  const context = sampleRecentContext(latestStatus?.runtime || {});
  renderSampleRecentPanel(context.selected, context.versionLabel, context.versionTotal, options);
}

function renderSampleRecentPanel(selected = {}, versionLabel = selectedSampleVersion, versionTotal = 0, options = {}) {
  if (!ids.sampleRecentV7) return;
  const expectedOffset = (Math.max(1, sampleRecentPage) - 1) * SAMPLE_RECENT_PAGE_SIZE;
  const currentCandidatePageReady = (
    String(sampleRecentMeta.version || "").toUpperCase() === String(versionLabel || selectedSampleVersion).toUpperCase()
    && Number(sampleRecentMeta.offset || 0) === expectedOffset
  );
  const fallbackRecent = sampleRecentPage === 1 && Array.isArray(selected.recent_samples) ? selected.recent_samples : [];
  const recent = currentCandidatePageReady ? sampleRecentRows : fallbackRecent;
  const totalCandidates = currentCandidatePageReady ? Number(sampleRecentMeta.total || 0) : versionTotal;
  const rawTotalCandidates = currentCandidatePageReady
    ? Number(sampleRecentMeta.raw_total || sampleRecentMeta.total || 0)
    : (toNumber(selected.raw_would_trade_count) || versionTotal);
  const excludedCandidates = currentCandidatePageReady
    ? Number(sampleRecentMeta.rtds_abnormal_excluded_count || 0)
    : (toNumber(selected.rtds_abnormal_excluded_count) || 0);
  const totalPages = currentCandidatePageReady
    ? sampleRecentTotalPages(sampleRecentMeta)
    : (totalCandidates > 0 ? Math.ceil(totalCandidates / SAMPLE_RECENT_PAGE_SIZE) : 0);
  const displayPage = totalCandidates > 0 ? Math.min(Math.max(1, sampleRecentPage), Math.max(1, totalPages)) : 0;
  ids.sampleRecentMeta.textContent = sampleRecentLoading
    ? `${safe(versionLabel)} · 加载中`
    : `${safe(versionLabel)} · 第 ${displayPage} / ${totalPages} 页`;
  if (ids.sampleRecentPageInfo) {
    const loadedStart = totalCandidates > 0 ? expectedOffset + 1 : 0;
    const visibleCount = sampleRecentLoading && !currentCandidatePageReady ? SAMPLE_RECENT_PAGE_SIZE : recent.length;
    const loadedEnd = totalCandidates > 0 ? Math.min(expectedOffset + visibleCount, totalCandidates) : 0;
    ids.sampleRecentPageInfo.textContent = totalCandidates > 0
      ? `第 ${displayPage} / ${totalPages} 页 · ${loadedStart}-${loadedEnd} / ${totalCandidates} 条 · 原始 ${rawTotalCandidates} · RTDS排除 ${excludedCandidates}`
      : "第 0 / 0 页 · 共 0 条";
  }
  if (ids.sampleRecentPrevPage) {
    ids.sampleRecentPrevPage.disabled = sampleRecentLoading || totalPages === 0 || sampleRecentPage <= 1;
  }
  if (ids.sampleRecentNextPage) {
    ids.sampleRecentNextPage.disabled = sampleRecentLoading || totalPages === 0 || sampleRecentPage >= totalPages;
  }

  // 分页加载期间保留当前表格行，只更新页码和按钮状态，避免整个候选卡片闪动。
  if (!sampleRecentLoading) {
    ids.sampleRecentV7.innerHTML = recent.length
      ? recent.map(sampleRecentRow).join("")
      : sampleEmptyRow(9, `暂无 ${safe(versionLabel)} 候选`);
  }
  if (options.autoLoad !== false && samplePageActive() && !currentCandidatePageReady && !sampleRecentLoading) {
    loadSampleCandidates({ renderLoading: false, localOnly: true }).catch(showError);
  }
}

function renderSampleProgress(runtime = {}, options = {}) {
  if (!ids.sampleProgressCards) return;
  const source = runtime || {};
  const renderKey = sampleProgressRenderKey(source);
  if (!options.force && renderKey === lastSampleProgressRenderKey) return;
  lastSampleProgressRenderKey = renderKey;

  const variant = sampleProgressVariant(source, selectedSampleVersion);
  if (!variant) {
    ids.sampleProgressMeta.textContent = `${safe(selectedSampleVersion)} 诊断组合未加载`;
    ids.sampleProgressSummary.innerHTML = "";
    ids.sampleProgressBars.innerHTML = "";
    ids.sampleProgressCards.innerHTML = `<div class="sample-empty">未找到 ${safe(sampleVariantId(selectedSampleVersion))}</div>`;
    ids.sampleDirectionStats.innerHTML = sampleEmptyRow(5, "暂无方向样本");
    ids.sampleBucketStats.innerHTML = sampleEmptyRow(5, "暂无时间桶样本");
    ids.sampleRecentMeta.textContent = "0 条";
    if (ids.sampleRecentPageInfo) ids.sampleRecentPageInfo.textContent = "第 0 / 0 页 · 共 0 条";
    if (ids.sampleRecentPrevPage) ids.sampleRecentPrevPage.disabled = true;
    if (ids.sampleRecentNextPage) ids.sampleRecentNextPage.disabled = true;
    ids.sampleRecentV7.innerHTML = sampleEmptyRow(9, "暂无候选");
    return;
  }

  const experiments = source.strategy_experiments || {};
  const summary = variant.aggressive_edge_v2_shadow_summary || {};
  if (ids.sampleVersion && ids.sampleVersion.value !== selectedSampleVersion) {
    ids.sampleVersion.value = selectedSampleVersion;
  }
  const selected = sampleVersionSummary(summary);
  const versionLabel = selected.version || selectedSampleVersion;
  const allTotal = toNumber(summary.total_count) || 0;
  const rawAllTotal = toNumber(summary.raw_total_count) || allTotal;
  const rtdsExcluded = toNumber(summary.rtds_abnormal_excluded_count) || 0;
  const allSettled = toNumber(summary.settled_count) || 0;
  const rawAllSettled = toNumber(summary.raw_settled_count) || allSettled;
  const baseSettled = toNumber(summary.base_would_trade_settled_count) || 0;
  const versionTotal = toNumber(selected.would_trade_count) || 0;
  const rawVersionTotal = toNumber(selected.raw_would_trade_count) || versionTotal;
  const versionRtdsExcluded = toNumber(selected.rtds_abnormal_excluded_count) || 0;
  const versionSettled = toNumber(selected.settled_count) || 0;
  const rawVersionSettled = toNumber(selected.raw_settled_count) || versionSettled;
  const versionUnsettled = Math.max(0, toNumber(selected.unsettled_count) ?? (versionTotal - versionSettled));
  const versionWin = toNumber(selected.win_count) || 0;
  const versionLoss = toNumber(selected.loss_count) || 0;
  const reviewMissing = Math.max(0, SAMPLE_REVIEW_TARGET - versionSettled);
  const stabilityMissing = Math.max(0, SAMPLE_STABILITY_TARGET - versionSettled);
  const liveReadiness = selected.live_readiness || {};
  const liveReadinessReasons = Array.isArray(liveReadiness.reasons) ? liveReadiness.reasons : [];
  const liveReadinessLabel = liveReadiness.label || "继续采样";
  const liveReadinessReason = liveReadinessReasons.length ? liveReadinessReasons[0] : "实盘预检通过后再准备 REAL";

  const qualityText = rtdsExcluded > 0 ? ` · RTDS异常排除 ${fmtNumberCell(rtdsExcluded, 0)}` : "";
  ids.sampleProgressMeta.textContent = `${safe(versionLabel)} 统一样本池 · ${safe(variant.combo || "Aggressive Edge")} · tick ${experiments.run_count || 0}${qualityText}`;
  ids.sampleProgressSummary.innerHTML = [
    sampleSummaryItem("状态", versionSettled >= SAMPLE_REVIEW_TARGET ? "可完整复盘" : "继续采样"),
    sampleSummaryItem("实盘", liveReadinessLabel),
    sampleSummaryItem("已结算", `${fmtNumberCell(versionSettled, 0)} / ${SAMPLE_REVIEW_TARGET}`),
    sampleSummaryItem("稳定线", `${fmtNumberCell(versionSettled, 0)} / ${SAMPLE_STABILITY_TARGET}`),
  ].join("");
  ids.sampleProgressBars.innerHTML = [
    sampleProgressBar("80 单复盘线", versionSettled, SAMPLE_REVIEW_TARGET),
    sampleProgressBar("100 单稳定性线", versionSettled, SAMPLE_STABILITY_TARGET),
  ].join("");
  ids.sampleProgressCards.innerHTML = [
    sampleMetricCard("全部影子样本", fmtNumberCell(allTotal, 0), "净化口径"),
    sampleMetricCard("原始影子样本", fmtNumberCell(rawAllTotal, 0), "未删除"),
    sampleMetricCard("RTDS异常排除", fmtNumberCell(rtdsExcluded, 0), "fallback窗口"),
    sampleMetricCard("已结算影子样本", fmtNumberCell(allSettled, 0), `原始 ${fmtNumberCell(rawAllSettled, 0)}`),
    sampleMetricCard("原始会下注样本", `${fmtNumberCell(baseSettled, 0)} 已结算`, "Aggressive Edge"),
    sampleMetricCard("原始会下注胜率", samplePctText(summary.base_would_win_rate_pct), "基准口径"),
    sampleMetricCard(`${versionLabel} 会放行样本`, fmtNumberCell(versionTotal, 0), "诊断候选"),
    sampleMetricCard(`${versionLabel} 原始候选`, fmtNumberCell(rawVersionTotal, 0), `RTDS排除 ${fmtNumberCell(versionRtdsExcluded, 0)}`),
    sampleMetricCard(`${versionLabel} 已结算样本`, fmtNumberCell(versionSettled, 0), `原始 ${fmtNumberCell(rawVersionSettled, 0)}`),
    sampleMetricCard(`${versionLabel} 未结算样本`, fmtNumberCell(versionUnsettled, 0), "等待终局"),
    sampleMetricCard(`${versionLabel} 胜`, fmtNumberCell(versionWin, 0), "已结算"),
    sampleMetricCard(`${versionLabel} 负`, fmtNumberCell(versionLoss, 0), "已结算"),
    sampleMetricCard(`${versionLabel} 胜率`, samplePctText(selected.win_rate_pct), "模拟命中"),
    sampleMetricCard(`${versionLabel} 模拟 ROI`, sampleSignedPctText(selected.simulated_roi_pct), "按 1 单位本金"),
    sampleMetricCard("实盘准入", safe(liveReadinessLabel), liveReadinessReason),
    sampleMetricCard("距离复盘线", reviewMissing ? `还差 ${fmtNumberCell(reviewMissing, 0)} 单` : "已达到", "80 单"),
    sampleMetricCard("距离稳定性线", stabilityMissing ? `还差 ${fmtNumberCell(stabilityMissing, 0)} 单` : "已达到", "100 单"),
  ].join("");

  ids.sampleDirectionStats.innerHTML = sampleDirectionRows(selected.direction_stats || []);
  ids.sampleBucketStats.innerHTML = sampleBucketRows(selected.bucket_stats || []);
  renderSampleRecentPanel(selected, versionLabel, versionTotal);
}

function sampleSummaryItem(label, value) {
  return `<span><b>${safe(label)}</b>${safe(value)}</span>`;
}

function sampleMetricCard(label, valueHtml, note) {
  return `
    <div class="sample-metric">
      <span>${safe(label)}</span>
      <strong>${valueHtml}</strong>
      <small>${safe(note)}</small>
    </div>
  `;
}

function sampleProgressBar(label, value, target) {
  const current = Math.max(0, toNumber(value) || 0);
  const max = Math.max(1, toNumber(target) || 1);
  const pct = Math.max(0, Math.min(100, current / max * 100));
  return `
    <div class="sample-progress-bar">
      <div class="sample-progress-bar-head">
        <span>${safe(label)}</span>
        <strong>${fmtNumberCell(current, 0)} / ${fmtNumberCell(max, 0)}</strong>
      </div>
      <div class="sample-progress-track" aria-hidden="true"><span style="width:${pct.toFixed(2)}%"></span></div>
    </div>
  `;
}

function samplePctText(value) {
  const parsed = toNumber(value);
  return parsed == null ? "样本不足" : `${fmtNumberCell(parsed, 2)}%`;
}

function sampleSignedPctText(value) {
  const parsed = toNumber(value);
  if (parsed == null) return "样本不足";
  const klass = cls(parsed);
  const prefix = parsed > 0 ? "+" : "";
  return `<span class="${klass}">${prefix}${fmtNumberCell(parsed, 2)}%</span>`;
}

function sampleEmptyRow(colspan, text) {
  return `<tr><td colspan="${Math.max(1, colspan)}" class="empty">${safe(text)}</td></tr>`;
}

function sampleStatMap(rows, key) {
  const map = new Map();
  for (const row of Array.isArray(rows) ? rows : []) {
    map.set(String(row?.[key] || ""), row);
  }
  return map;
}

function sampleDirectionRows(rows) {
  const map = sampleStatMap(rows, "side");
  return ["Down", "Up"].map((side) => {
    const row = map.get(side) || {};
    const settled = toNumber(row.settled_count) || 0;
    const win = toNumber(row.win_count) || 0;
    const loss = toNumber(row.loss_count) || 0;
    return `
      <tr>
        <td><span class="${sideClass(side)}">${safe(side)}</span></td>
        <td>${fmtNumberCell(settled, 0)}</td>
        <td>${fmtNumberCell(win, 0)}</td>
        <td>${fmtNumberCell(loss, 0)}</td>
        <td>${samplePctText(row.win_rate_pct)}</td>
      </tr>
    `;
  }).join("");
}

function sampleBucketRows(rows) {
  const map = sampleStatMap(rows, "bucket");
  return ["m0", "m1", "m2", "m3", "m4"].map((bucket) => {
    const row = map.get(bucket) || {};
    const settled = toNumber(row.settled_count) || 0;
    const win = toNumber(row.win_count) || 0;
    const loss = toNumber(row.loss_count) || 0;
    return `
      <tr>
        <td class="mono-cell">${safe(bucket)}</td>
        <td>${fmtNumberCell(settled, 0)}</td>
        <td>${fmtNumberCell(win, 0)}</td>
        <td>${fmtNumberCell(loss, 0)}</td>
        <td>${samplePctText(row.win_rate_pct)}</td>
      </tr>
    `;
  }).join("");
}

function sampleRecentRow(row) {
  const bucket = String(row?.sample_key || "").split(":")[0] || "-";
  const state = row?.would_win == null ? "未结算" : Number(row.would_win) === 1 ? "赢" : "输";
  const stateClass = row?.would_win == null ? "" : Number(row.would_win) === 1 ? "positive" : "negative";
  return `
    <tr>
      <td>${fmtDateTimeCell(row?.created_at)}</td>
      <td class="mono-cell">${safe(row?.round_id || "-")}</td>
      <td class="mono-cell">${safe(bucket)}</td>
      <td><span class="${sideClass(row?.side)}">${safe(row?.side || "-")}</span></td>
      <td>${fmtNumberCell(row?.entry_price, 4)}</td>
      <td>${fmtSignedBpsCell(row?.move_bps)}</td>
      <td>${fmtNumberCell(row?.risk_score, 4)}</td>
      <td><span class="${stateClass}">${safe(state)}</span></td>
      <td><span class="${sideClass(row?.outcome)}">${safe(row?.outcome || "-")}</span></td>
    </tr>
  `;
}

function experimentRenderKey(experiments, variants, decision = {}, profit = {}) {
  return JSON.stringify({
    enabled: Boolean(experiments.enabled),
    official_broadcast_count: experiments.official_broadcast_count || 0,
    decision: {
      status: decision.status,
      leader: decision.current_leader_variant_id,
      recommended: decision.recommended_variant_id,
      ready: decision.ready_count,
      pending: decision.pending_count,
      disqualified: decision.disqualified_count,
      total: decision.total_count,
    },
    profit: {
      status: profit.status,
      leader: profit.current_profit_leader_variant_id,
      winner: profit.winner_variant_id,
      pnl: profit.current_profit_leader_pnl,
      ready: profit.ready_count,
      pending: profit.pending_count,
      disqualified: profit.disqualified_count,
    },
    expanded: expandedExperimentId,
    loading: loadingExperimentId,
    detail_keys: [...experimentDetailCache.keys()],
    variants: variants.map((row) => ({
      id: row.variant_id,
      pnl: row.recent_trades_summary?.total_pnl,
      roi: row.recent_trades_summary?.roi_pct,
      wins: row.recent_trades_summary?.win_count,
      settled: row.recent_trades_summary?.settled_count,
      fill_rate: row.order_summary?.fill_rate,
      orders: row.order_summary?.total_count,
      rejected: row.order_summary?.rejected_count,
      expired: row.order_summary?.expired_count,
      canceled: row.order_summary?.canceled_count,
      score: row.review_score?.score,
      decision: row.review_score?.decision,
      sample: row.review_score?.sample_status,
      open: row.metrics?.open_trades,
      active: row.active_orders,
      signal: row.last_signal?.side,
      error: row.last_error,
      official_error: row.official_broadcast_error,
    })),
  });
}

function rankExperimentVariants(variants) {
  const anySettled = variants.some((row) => (toNumber(row.recent_trades_summary?.settled_count) || 0) > 0);
  if (!anySettled) return [...variants];
  return [...variants].sort((a, b) => {
    const scoreA = toNumber(a.review_score?.score) || 0;
    const scoreB = toNumber(b.review_score?.score) || 0;
    const settledA = toNumber(a.recent_trades_summary?.settled_count) || 0;
    const settledB = toNumber(b.recent_trades_summary?.settled_count) || 0;
    const pnlA = toNumber(a.recent_trades_summary?.total_pnl) || 0;
    const pnlB = toNumber(b.recent_trades_summary?.total_pnl) || 0;
    const roiA = toNumber(a.recent_trades_summary?.roi_pct) || 0;
    const roiB = toNumber(b.recent_trades_summary?.roi_pct) || 0;
    if (Math.abs(scoreA - scoreB) > 0.000001) return scoreB - scoreA;
    if (settledA !== settledB && (settledA === 0 || settledB === 0)) return settledB - settledA;
    if (Math.abs(pnlA - pnlB) > 0.000001) return pnlB - pnlA;
    if (Math.abs(roiA - roiB) > 0.000001) return roiB - roiA;
    return String(a.variant_id || "").localeCompare(String(b.variant_id || ""));
  });
}

function paperStrategyReason(row, account) {
  const event = account?.last_event;
  const blocking = ["DATA_WAIT", "EXECUTION_WAIT", "ENTRY_LIMIT", "PAUSED"].includes(event?.code);
  const reason = row.last_error || (blocking && event.message) || row.last_signal?.reason || event?.message || "等待新行情";
  const cash = row.metrics?.cash_balance;
  const stake = account?.rules?.stake_dollars;
  if (account?.crossing?.budget_blocked) {
    const budget = crossingBudgetReason(account.crossing, account.rules);
    return row.last_error || (blocking && event.code !== "ENTRY_LIMIT") ? `${budget} · ${reason}` : budget;
  }
  // 资金检查发生在有信号之后。页面也显示持续存在的预算缺口，便于区分资金和行情。
  if (cash != null && stake != null && Number.isFinite(Number(cash)) && Number(stake) > 0 &&
      Number(cash) + 0.000001 < Number(stake)) {
    const budget = `模拟资金不足，可用 ${fmtMoneyCell(cash)}，每笔需 ${fmtMoneyCell(stake)}`;
    return row.last_error || (blocking && event.code !== "ENTRY_LIMIT") ? `${budget} · ${reason}` : budget;
  }
  return reason;
}

function renderExperimentRow(row, account) {
  const metrics = row.metrics || {};
  const summary = row.recent_trades_summary || {};
  const isMain = row.variant_id === "MAIN";
  const crossing = isCrossingPaperStrategy(row.variant_id);
  const detailOpen = expandedExperimentId === row.variant_id;
  return `<tr data-strategy-id="${safe(row.variant_id)}">
    <td><strong>${safe(row.combo)}</strong></td>
    <td>${safe(row.role)}</td>
    <td>${fmtMoneyCell(metrics.total_equity)}</td>
    <td>${fmtSignedMoneyCell(metrics.realized_pnl)}</td>
    <td>${fmtNumberCell(summary.settled_count, 0)}</td>
    <td>${fmtPctCell(crossing && !summary.settled_count ? null : summary.win_rate)}</td>
    <td>${fmtNumberCell(metrics.open_trades, 0)}</td>
    <td class="reason-cell">${safe(paperStrategyReason(row, account))}</td>
    <td>${crossing ? `<button class="table-action" type="button" data-crossing-account="${safe(row.variant_id)}">查看模拟账户</button>` :
      row.variant_id === window.FirstStrongPaper?.id ? '<button class="table-action" type="button" data-first-strong-account>查看账户</button>' :
      isMain ? '<button class="table-action" type="button" data-main-strategy>查看主账户</button>' :
      `<button class="table-action" type="button" data-experiment-id="${safe(row.variant_id)}">${detailOpen ? "收起" : "详情"}</button>`}</td>
    </tr>${!isMain && detailOpen ? renderExperimentDetailRow(row.variant_id, 9) : ""}`;
}

function renderExperimentDetailRow(variantId, colspan) {
  const detail = experimentDetailCache.get(variantId);
  const body = loadingExperimentId === variantId
    ? `<div class="experiment-detail-empty">加载组合详情...</div>`
    : experimentDetailHtml(detail);
  return `
    <tr class="experiment-detail-row">
      <td colspan="${Math.max(1, colspan)}">${body}</td>
    </tr>
  `;
}

function experimentDetailHtml(detail) {
  if (!detail || !detail.variant) return `<div class="experiment-detail-empty">暂无组合详情</div>`;
  const variant = detail.variant || {};
  const tradePage = detail.recent_trades_page || {};
  const orderPage = detail.recent_orders_page || {};
  const trades = Array.isArray(tradePage.recent_trades) ? tradePage.recent_trades.slice(0, 6) : [];
  const orders = Array.isArray(orderPage.recent_orders) ? orderPage.recent_orders.slice(0, 6) : [];
  const summary = variant.recent_trades_summary || {};
  const orderSummary = variant.order_summary || {};
  const review = variant.review_score || {};
  const learning = variant.adaptive_learning || {};
  const learningState = {
    BASELINE_SHADOW: "基线运行 · 新校准验证中", VALIDATED: "新校准已参与评估", FALLBACK: "已退回基线 · 继续验证",
    READY: "持续校准", WARMING: "基线评估 · 校准样本积累中",
    BASELINE_FALLBACK: "样本不足，按基线评估", CALIBRATING: "近期样本校准",
    ADAPTING: "近期样本校准", COST_REJECTED: "费用后优势不足", UNAVAILABLE: "学习模型不可用",
  };
  const validationState = learning.last_validation_state || learning.validation?.state;
  const learningStatus = validationState || learning.last_adaptive_state || learning.state || "WARMING";
  const learningErrors = Array.isArray(learning.source_errors) ? learning.source_errors : Object.entries(learning.source_errors || {}).map(([source, error]) => `${source}: ${error}`);
  const adaptiveReason = learning.last_adaptive_reason || learning.last_reason || "每次评估都会继续检查最新行情与费用后优势。";
  const validationReason = learning.last_validation_reason || learning.validation?.reason;
  const scoreText = value => value == null || !Number.isFinite(Number(value)) ? "—" : `${(Number(value) * 100).toFixed(2)}%`;
  const learningPanel = variant.variant_id === "MAIN_ADAPTIVE"
    ? (learning.v3 ? adaptiveV3Panel(learning) : `<div class="experiment-learning-panel">
        <h3>${String(learning.model_version || "").endsWith("-v2") ? "自适应成长 V2 · 学习与纠正" : "自适应学习状态"}</h3>
        <div class="experiment-detail-metrics">
          ${experimentMetric("学习状态", safe(learningState[learningStatus] || learningStatus))}
          ${experimentMetric("已记录成交样本", fmtNumberCell(learning.total_samples, 0))}
          ${experimentMetric("独立市场样本", fmtNumberCell(learning.unique_markets, 0))}
          ${experimentMetric("近期有效权重", fmtNumberCell(learning.effective_samples, 1))}
          ${experimentMetric("旧校准分数已隔离", fmtNumberCell(learning.excluded_legacy_samples, 0))}
          ${experimentMetric("候选观察 / 已结算", `${fmtNumberCell(learning.shadow_observations, 0)} / ${fmtNumberCell(learning.shadow_resolved, 0)}`)}
          ${experimentMetric("本次原始分数", scoreText(learning.last_base_score))}
          ${experimentMetric("本次采用分数", scoreText(learning.last_adaptive_score))}
          ${experimentMetric("候选校准分数", scoreText(learning.last_candidate_score))}
          ${experimentMetric("前向验证市场", fmtNumberCell(learning.validation?.samples ?? learning.last_validation_samples, 0))}
          ${experimentMetric("本次分数修正", learning.last_adjustment == null ? "—" : `${Number(learning.last_adjustment) >= 0 ? "+" : ""}${(Number(learning.last_adjustment) * 100).toFixed(2)} 个百分点`)}
          ${experimentMetric("本次费用后优势", scoreText(learning.last_expected_edge))}
        </div>
        <p class="experiment-detail-empty">当前评估：${safe(adaptiveReason)}</p>
        ${validationReason ? `<p class="experiment-detail-empty">校准验证：${safe(validationReason)}</p>` : ""}
        <p class="experiment-detail-empty">近期结果权重更高，同一市场最多计一票。新校准通过后续结算验证才参与评估，未通过或退化时按基线继续运行；候选观察不计作成交或收益。</p>
        ${learningErrors.length ? `<p class="experiment-detail-empty negative">学习数据读取提示：${safe(learningErrors.join("；"))}</p>` : ""}
      </div>`)
    : "";
  const fastPanel = variant.variant_id === "MAIN_OPTIMIZED_FAST"
    ? fastPolicyPanel(variant.fast_policy, variant.last_signal)
    : "";
  const plusPanel = variant.variant_id === "MAIN_OPTIMIZED_PLUS"
    ? plusPolicyPanel(variant.plus_policy, variant.last_signal)
    : "";
  return `
    <div class="experiment-detail">
      ${variant.variant_id === EXIT_SETTLE_ID ? `<p>${safe(variant.role || "限价买入，通过官方结果结算。")}</p>
        <button type="button" class="table-action" data-exit-settle-account>查看 Paper 账户与完整记录</button>` : ""}
      <div class="experiment-detail-metrics">
        ${variant.variant_id === EXIT_SETTLE_ID
          ? experimentMetric("每笔模拟买入", fmtMoneyCell(variant.stake_dollars)) + experimentMetric("累计手续费", fmtMoneyCell(variant.metrics?.fees))
          : experimentMetric("评分", `<span class="${scoreClass(review.score)}">${fmtNumberCell(review.score, 2)}</span>`) + experimentMetric("决策", safe(review.decision))}
        ${experimentMetric("净盈亏", fmtSignedMoneyCell(summary.total_pnl))}
        ${experimentMetric("ROI", fmtSignedPctCell(summary.roi_pct))}
        ${isForecastPaperStrategy(variant.variant_id)
          ? experimentMetric("提前卖出 / 到期结算", `${fmtNumberCell(summary.early_exit_count, 0)} / ${fmtNumberCell(summary.official_count, 0)}`)
          : experimentMetric("官方/兜底", `${fmtNumberCell(summary.official_count, 0)} / ${fmtNumberCell(summary.chainlink_count, 0)}`)}
        ${variant.variant_id === EXIT_SETTLE_ID
          ? experimentMetric("盘中最大回撤", fmtMoneyCell(variant.metrics?.max_drawdown)) + experimentMetric("较候选共同对照", fmtSignedMoneyCell(variant.excess_vs_control))
          : experimentMetric("成交率", fmtPctCell(orderSummary.fill_rate)) + experimentMetric("订单", `${fmtNumberCell(orderSummary.total_count, 0)} 总 · ${fmtNumberCell(orderSummary.active_count, 0)} 活跃`)}
      </div>
      ${isForecastPaperStrategy(variant.variant_id) ? `<button type="button" class="table-action" data-forecast-account="${safe(variant.variant_id)}">查看本局判断与开仓对照</button>` : ""}
      ${variant.variant_id === EXIT_SETTLE_ID ? "" : `<div class="experiment-score-reasons">${experimentScoreReasons(review)}</div>`}
      ${learningPanel}
      ${fastPanel}
      ${plusPanel}
      <div class="experiment-detail-grid">
        <div class="experiment-detail-section">
          <h3>最近交易</h3>
          ${experimentTradesTable(trades)}
        </div>
        <div class="experiment-detail-section">
          <h3>订单流水</h3>
          ${experimentOrdersTable(orders)}
        </div>
      </div>
    </div>
  `;
}

function adaptiveV3Panel(learning) {
  const v3 = learning.v3 || {};
  const validation = v3.validation || learning.validation || {};
  const prediction = v3.last_prediction || {};
  const execution = v3.execution || {};
  const seed = v3.historical_seed || {};
  const model = v3.model || {};
  const counts = model.counts || {};
  const features = v3.latest_features || {};
  const assessmentAt = Number(v3.last_assessment_at);
  const assessmentTime = v3.last_assessment_at != null && Number.isFinite(assessmentAt)
    ? new Date(assessmentAt * 1000).toLocaleString("zh-CN", { hour12: false }) : "尚无完整评估";
  const number = (value, digits = 2) => value == null || !Number.isFinite(Number(value)) ? "—" : Number(value).toFixed(digits);
  const percent = value => value == null || !Number.isFinite(Number(value)) ? "—" : `${(Number(value) * 100).toFixed(2)}%`;
  const delta = value => value == null || !Number.isFinite(Number(value)) ? "—" : `${Number(value) >= 0 ? "+" : ""}${(Number(value) * 100).toFixed(2)} 个百分点`;
  const bps = value => value == null || !Number.isFinite(Number(value)) ? "—" : `${Number(value) >= 0 ? "+" : ""}${Number(value).toFixed(2)} bps`;
  const active = validation.passed === true && v3.shadow_only === false;
  const adjustedTrades = Number(execution.actual_adjusted_trades) || 0;
  const status = active ? (adjustedTrades > 0 ? "候选修正已用于开仓" : "验证通过 · 修正可参与评估") : "基线继续开仓 · 候选对照中";
  const healthErrors = Array.isArray(learning.source_errors) ? learning.source_errors : Object.entries(learning.source_errors || {}).map(([source, error]) => `${source}: ${error}`);
  const reason = learning.last_entry_reason || learning.last_adaptive_reason || prediction.reason || "正在评估最新行情与含费成本。";
  const coverage = v3.feature_coverage || {};
  const selection = validation.selection || {};
  const featureRows = [
    ["10 秒动量", "v3_momentum_10_bps", bps],
    ["30 秒动量", "v3_momentum_30_bps", bps],
    ["60 秒动量", "v3_momentum_60_bps", bps],
    ["历史波动", "v3_volatility_bps", value => value == null ? "—" : `${number(value)} bps`],
    ["趋势偏离", "v3_trend_gap_bps", bps],
    ["本方向买卖价差", "v3_spread", value => value == null ? "—" : `$${number(value, 3)}`],
  ];
  const featureMetrics = featureRows.map(([label, key, format]) => experimentMetric(label, format(features[key]))).join("");
  const coverageValue = (key) => {
    const value = coverage[key] ?? model.feature_counts?.[key];
    return value && typeof value === "object" ? value.available ?? value.count ?? value.rows : value;
  };
  const featureCoverage = featureRows.map(([label, key]) => `${label} ${number(coverageValue(key), 0)}`).join(" · ");
  return `<section class="experiment-learning-panel experiment-learning-v3" aria-label="自适应成长 V3 行情纠错">
    <div class="adaptive-v3-heading"><h3>自适应成长 V3 · 行情纠错</h3><span class="adaptive-v3-status ${active ? "is-active" : "is-observing"}">${safe(status)}</span></div>
    <p class="experiment-detail-empty">以原始预测为基础学习行情误差。候选分数与实际采用分数分别记录；采集正常或模型已就绪，不代表修正已经生效。</p>
    <div class="experiment-detail-metrics">
      ${experimentMetric("V3 已结成交", number(execution.v3_trades, 0))}
      ${experimentMetric("已结中采用修正", number(execution.actual_adjusted_trades, 0))}
      ${experimentMetric("已载入历史样本", number(seed.rows, 0))}
      ${experimentMetric("本轮训练独立市场", number(counts.canonical_samples ?? counts.unique_markets ?? counts.training_samples ?? counts.samples, 0))}
      ${experimentMetric("V3 前向验证市场", number(validation.samples, 0))}
      ${experimentMetric("V3 验证观察时长", validation.observation_hours == null ? "—" : `${number(validation.observation_hours, 1)} 小时`)}
      ${experimentMetric("本次原始分数", percent(learning.last_base_score))}
      ${experimentMetric("本次采用分数", percent(learning.last_adaptive_score))}
      ${experimentMetric("本次实际修正", delta(learning.last_adjustment))}
      ${experimentMetric("本次候选分数", percent(learning.last_candidate_score))}
      ${experimentMetric("本次费用后优势", percent(learning.last_expected_edge))}
    </div>
    <p class="experiment-detail-empty">当前评估：${safe(reason)}</p>
    <p class="experiment-detail-empty">候选验证：${safe(validation.reason || "新版本正在记录同一机会的基线与候选判断；基线继续开仓。")}</p>
    <div class="adaptive-v3-comparison">
      <h4>同机会的前向对照</h4>
      <div class="experiment-detail-metrics">
        ${experimentMetric("基线预测误差", number(validation.raw_brier, 4))}
        ${experimentMetric("候选预测误差", number(validation.candidate_brier, 4))}
        ${experimentMetric("基线报价理论值 / 机会", number(validation.raw_quote_utility, 4))}
        ${experimentMetric("候选报价理论值 / 机会", number(validation.candidate_quote_utility, 4))}
        ${experimentMetric("基线理论回撤", number(validation.raw_drawdown, 3))}
        ${experimentMetric("候选理论回撤", number(validation.candidate_drawdown, 3))}
        ${experimentMetric("候选漏掉盈利机会", number(selection.missed_winners, 0))}
        ${experimentMetric("候选避开亏损机会", number(selection.prevented_losers, 0))}
        ${experimentMetric("候选新增盈利 / 亏损机会", `${number(selection.added_winners, 0)} / ${number(selection.added_losers, 0)}`)}
      </div>
      <p class="experiment-detail-empty">预测误差越低越好。报价理论值含费、按每机会 $1 预算计算，回撤采用同一预算口径；不等于实际成交收益，未重放深度、延迟和资金占用。</p>
    </div>
    <div class="adaptive-v3-features">
      <h4>最近完整评估 · 可用行情特征</h4>
      <p class="experiment-detail-empty">评估时间：${safe(assessmentTime)} · 当次基线 ${percent(prediction.base_score)} / 候选 ${percent(prediction.score)} · 候选修正 ${delta(prediction.delta)}。当前是否开仓以页面上方的本次评估为准。</p>
      <div class="experiment-detail-metrics">${featureMetrics}</div>
      <p class="experiment-detail-empty">可恢复历史特征市场数：${safe(featureCoverage)}。缺失显示 —，不补造历史行情或盘口。</p>
    </div>
    ${healthErrors.length ? `<p class="experiment-detail-empty negative">学习数据读取提示：${safe(healthErrors.join("；"))}</p>` : ""}
  </section>`;
}

function fastPolicyPanel(snapshot, lastSignal) {
  const policy = snapshot || {};
  const params = policy.parameters || {};
  const decision = policy.last_decision || {};
  const number = (value, digits = 2) => value == null || !Number.isFinite(Number(value))
    ? "—" : Number(value).toFixed(digits);
  const percent = value => value == null || !Number.isFinite(Number(value))
    ? "—" : `${(Number(value) * 100).toFixed(2)}%`;
  const price = value => value == null || !Number.isFinite(Number(value))
    ? "—" : `$${Number(value).toFixed(3)}`;
  const reason = decision.reason || lastSignal?.reason || "正在读取最新行情，按本策略条件评估。";
  return `<section class="experiment-fast-panel" aria-label="优化极速版开仓条件">
    <h3>优化极速版 · 开仓条件与当前评估</h3>
    <p class="experiment-detail-empty">独立 Paper 对照 · ${safe(policy.policy_version || "正在读取策略版本")}</p>
    <div class="experiment-detail-metrics">
      ${experimentMetric("最高买入价", price(params.max_entry_price))}
      ${experimentMetric("最低模型分数", percent(params.min_confidence))}
      ${experimentMetric("最低费用后优势", percent(params.min_edge))}
      ${experimentMetric("最低预期成本回报", percent(params.min_expected_roi))}
      ${experimentMetric("入场剩余时间", `${number(params.min_time_left_seconds, 0)}–${number(params.max_time_left_seconds, 0)} 秒`)}
      ${experimentMetric("最大买卖价差", price(params.max_spread))}
      ${experimentMetric("最大追价幅度", price(params.max_entry_slippage))}
      ${experimentMetric("最低可成交深度", `${number(params.min_depth_multiple, 1)} 倍单笔预算`)}
      ${experimentMetric("同一期入场", params.one_entry_per_market === true ? "最多一次成交，不反手" : params.one_entry_per_market === false ? "按当前入场规则" : "—")}
      ${experimentMetric("连续方向确认", `${number(params.confirmation_samples, 0)} 个源时间预测`)}
      ${experimentMetric("确认跨度", `${number(params.confirmation_seconds, 0)} 秒`)}
    </div>
    <p class="experiment-detail-empty">当前评估：${safe(reason)}</p>
    <div class="experiment-detail-metrics">
      ${experimentMetric("本次模型分数", percent(decision.score))}
      ${experimentMetric("本次买入价", price(decision.entry_price))}
      ${experimentMetric("本次含费成本", price(decision.all_in_cost))}
      ${experimentMetric("本次费用后优势", percent(decision.expected_edge))}
      ${experimentMetric("本次预期成本回报", percent(decision.expected_roi))}
      ${experimentMetric("本期剩余时间", decision.time_left_seconds == null ? "—" : `${number(Math.max(0, Number(decision.time_left_seconds)), 0)} 秒`)}
    </div>
    <p class="experiment-detail-empty">方向确认使用已有行情历史，不是等待重新收集训练样本。历史筛选用于形成研究规则，实际收益优势仍由后续 Paper 对照检验。模型分数和预期回报是估算，策略名称不代表收益保证。</p>
  </section>`;
}

function plusPolicyPanel(snapshot, lastSignal) {
  const policy = snapshot || {};
  const params = policy.parameters || {};
  const decision = policy.last_decision || {};
  const comparison = policy.comparison || {};
  const number = (value, digits = 2) => value == null || !Number.isFinite(Number(value))
    ? "—" : Number(value).toFixed(digits);
  const percent = value => value == null || !Number.isFinite(Number(value))
    ? "—" : `${(Number(value) * 100).toFixed(2)}%`;
  const price = value => value == null || !Number.isFinite(Number(value))
    ? "—" : `$${Number(value).toFixed(3)}`;
  const at = value => value == null || !Number.isFinite(Number(value))
    ? "正在读取" : new Date(Number(value) * 1000).toLocaleString("zh-CN", { hour12: false });
  const reason = decision.reason || lastSignal?.reason || "正在读取最新行情，按本策略条件评估。";
  const baseline = comparison.baseline || {};
  const variant = comparison.variant || {};
  const moneyValue = value => value == null || !Number.isFinite(Number(value)) ? "—" : fmtSignedMoneyCell(value);
  const rows = [
    ["已结算笔数", "settled_trades", value => number(value, 0)],
    ["胜率", "win_rate", value => value == null ? "—" : `${number(value)}%`],
    ["实际净盈亏", "pnl", moneyValue],
    ["每笔折算 $5 净盈亏", "normalized_5_pnl", moneyValue],
    ["最大已实现回撤", "drawdown", value => value == null ? "—" : `$${number(value)}`],
    ["尚未结算", "open_trades", value => number(value, 0)],
  ];
  const comparisonReady = comparison.available !== false && comparison.started_at != null;
  return `<section class="experiment-plus-panel" aria-label="优化进阶版开仓条件与对照">
    <h3>优化进阶版 · 独立策略对照</h3>
    <p class="experiment-detail-empty">${safe(policy.policy_version || "正在读取策略版本")} · 沿用优化版方向判断与费用模型</p>
    <div class="experiment-detail-metrics">
      ${experimentMetric("同一期入场", params.one_entry_per_market === true ? "最多一次成交，不反手" : "—")}
      ${experimentMetric("Up 动量过滤", `最近 ${number(params.up_momentum_window_seconds, 0)} 秒上涨超过 ${number(params.up_momentum_max_bps)} bps 时跳过`)}
      ${experimentMetric("Down 动量过滤", "不增加此项过滤")}
      ${experimentMetric("晚入场观察", params.late_entry_filter_enabled === false ? `本期已过 ${number(params.late_entry_after_seconds, 0)} 秒，仅记录、不拦截` : "按当前策略配置")}
      ${experimentMetric("最低模型分数", percent(params.min_confidence))}
      ${experimentMetric("最低费用后优势", percent(params.min_edge))}
      ${experimentMetric("最高买入价", price(params.max_entry_price))}
      ${experimentMetric("最大买卖价差", price(params.max_spread))}
      ${experimentMetric("入场剩余时间", `${number(params.min_time_left_seconds, 0)}–${number(params.max_time_left_seconds, 0)} 秒`)}
    </div>
    <p class="experiment-detail-empty">当前评估：${safe(reason)}</p>
    <div class="experiment-detail-metrics">
      ${experimentMetric("本次候选方向", safe(decision.candidate_side || "—"))}
      ${experimentMetric("本次模型分数", percent(decision.score))}
      ${experimentMetric("本次买入价", price(decision.entry_price))}
      ${experimentMetric("本次含费成本", price(decision.all_in_cost))}
      ${experimentMetric("本次费用后优势", percent(decision.expected_edge))}
      ${experimentMetric("最近 30 秒 BTC 动量", decision.momentum_30_bps == null ? "—" : `${number(decision.momentum_30_bps)} bps`)}
      ${experimentMetric("本次是否晚入场", decision.late_entry == null ? "—" : decision.late_entry ? "是 · 仅观察" : "否")}
    </div>
    <p class="experiment-detail-empty">直接使用已有行情，不需要新增训练等待。新增过滤来自历史复盘，是否改善收益与胜率由以下前向对照检验。</p>
    <div class="optimized-plus-comparison">
      <h4>自新策略启动以来 / Paper</h4>
      <p class="experiment-detail-empty">${comparisonReady ? `${safe(at(comparison.started_at))} 至 ${safe(at(comparison.asof))}` : "正在读取独立账本与共同统计起点。"}</p>
      ${comparisonReady ? `<table class="optimized-plus-comparison-table">
        <thead><tr><th scope="col">指标</th><th scope="col">原优化版</th><th scope="col">优化进阶版</th></tr></thead>
        <tbody>${rows.map(([label, key, format]) => `<tr><th scope="row">${safe(label)}</th><td>${baseline.available === false ? "—" : format(baseline[key])}</td><td>${variant.available === false ? "—" : format(variant[key])}</td></tr>`).join("")}</tbody>
      </table>` : ""}
      <p class="experiment-detail-empty">${safe(comparison.note || "只比较共同起点之后新开的 Paper 交易。两者按各自条件实际执行，机会可能不同；不包含实盘，也不是同一机会的反事实回测。")}</p>
    </div>
  </section>`;
}

function experimentMetric(label, valueHtml) {
  return `<span><b>${safe(label)}</b>${valueHtml}</span>`;
}

function experimentScoreReasons(review) {
  const reasons = Array.isArray(review?.reasons) ? review.reasons : [];
  if (!reasons.length) return "";
  return reasons.map((item) => `<span>${safe(item)}</span>`).join("");
}

function scoreClass(value) {
  const parsed = toNumber(value);
  if (parsed == null) return "";
  if (parsed >= 70) return "positive";
  if (parsed < 40) return "negative";
  return "";
}

function experimentTradesTable(rows) {
  if (!rows.length) return `<div class="experiment-detail-empty">暂无最近交易</div>`;
  return `
    <table class="experiment-mini-table">
      <thead><tr><th>时间</th><th>方向</th><th>状态</th><th>盈亏</th><th>来源</th></tr></thead>
      <tbody>
        ${rows.map((row) => `
          <tr>
            <td>${fmtDateTimeCell(row.settled_at || row.opened_at)}</td>
            <td><span class="${sideClass(row.side)}">${safe(row.side)}</span></td>
            <td>${safe(row.status)}</td>
            <td>${fmtSignedMoneyCell(row.pnl)}</td>
            <td>${safe(row.settlement_source_label || row.settlement_source || "-")}</td>
          </tr>
        `).join("")}
      </tbody>
    </table>
  `;
}

function experimentOrdersTable(rows) {
  if (!rows.length) return `<div class="experiment-detail-empty">暂无订单流水</div>`;
  return `
    <table class="experiment-mini-table">
      <thead><tr><th>时间</th><th>方向</th><th>类型</th><th>状态</th><th>成交</th></tr></thead>
      <tbody>
        ${rows.map((row) => `
          <tr>
            <td>${fmtDateTimeCell(row.created_at)}</td>
            <td><span class="${sideClass(row.side)}">${safe(row.side)}</span></td>
            <td>${safe(row.order_type)}</td>
            <td>${orderStatusText(row.status)}</td>
            <td>${fmtNumberCell(row.filled_shares, 4)} / ${fmtMoneyCell(row.cash_spent)}</td>
          </tr>
        `).join("")}
      </tbody>
    </table>
  `;
}

function marketTargetPrice(market) {
  const target = toNumber(market?.target_price);
  return target != null && target > 0 ? target : null;
}

function displayTargetState(market) {
  const officialTarget = marketTargetPrice(market);
  if (officialTarget != null) {
    return { value: officialTarget, fallback: false, source: "market" };
  }
  const fallbackTarget = toNumber(priceState.target_price);
  if (fallbackTarget != null && fallbackTarget > 0 && priceState.target_price_fallback) {
    return { value: fallbackTarget, fallback: true, source: priceState.target_price_source || "fallback" };
  }
  return { value: null, fallback: false, source: null };
}

function renderMarket(data = latestStatus) {
  if (window.ManagedLiveUI?.active(data)) {
    window.ManagedLiveUI.market(data);
    return;
  }
  const runtime = data?.runtime || {};
  const aligned = Boolean(runtime.market_input_alignment?.enabled);
  const market = aligned ? runtime.current_market : activeMarket || runtime.current_market;
  const signal = ["MAIN_OPTIMIZED", "MAIN_ADAPTIVE", "MAIN_OPTIMIZED_FAST", "MAIN_OPTIMIZED_PLUS"].includes(parseAccountScope(accountScope).variantId) ? (runtime.last_signal || {}) : selectedAccountSignal(data);
  const pair = runtime.pair_strategy || {};
  const lastPairEvent = pair.last_event || {};
  const up = aligned ? runtime.paper_quotes?.Up || {} : quotes.Up || runtime.latest_quotes?.Up || {};
  const down = aligned ? runtime.paper_quotes?.Down || {} : quotes.Down || runtime.latest_quotes?.Down || {};
  const current = aligned ? runtime.paper_price?.chainlink ?? null : priceState.chainlink || runtime.latest_price?.chainlink || runtime.latest_price?.binance || null;
  const targetState = aligned ? {value:marketTargetPrice(market),fallback:false,source:"shared_verified"} : displayTargetState(market);
  const target = targetState.value;
  const distance = current && target ? ((current - target) / target) * 10_000 : null;
  const marketQuestion = market?.question || "-";
  const marketSlug = market?.slug || "-";
  const remaining = market ? fmtLeft(market.end_ts) : "-";
  const currentText = current == null ? "-" : money.format(current);
  const targetText = target == null ? "-" : `${money.format(target)}${targetState.fallback ? " 兜底" : ""}`;
  const targetTitle = targetState.fallback ? `fallback: ${targetState.source}` : "market.target_price";
  const distanceText = distance == null ? "-" : `${number.format(distance)} bps`;
  const pairCostText = pair.pair_cost == null ? "-" : number.format(pair.pair_cost);
  const pairBidText = pair.bid_sum == null ? "-" : number.format(pair.bid_sum);
  const signalSide = signal.side || "-";
  const signalReason = signal.reason || "-";
  const pairEvent = lastPairEvent.message || "-";
  const websocketText = aligned ? "Paper / 实盘共用行情" : `${marketWsStatus} / ${priceWsStatus}`;
  const chainlinkTime = fmtMs(aligned ? runtime.paper_price?.chainlink_updated_ms : priceState.chainlink_updated_ms);
  ids.markets.innerHTML = `
    <article class="market-row">
      <div class="market-top">
        <div class="market-title">
          <div class="market-symbol">BTC 5m</div>
          <div class="muted truncate" title="${safe(marketSlug)}">${safe(marketSlug)}</div>
        </div>
        <div class="market-price">${currentText}</div>
      </div>
      <div class="market-kpis">
        <div class="kpi"><span>剩余</span><strong>${remaining}</strong></div>
        <div class="kpi"><span>目标</span><strong title="${safe(targetTitle)}">${targetText}</strong></div>
        <div class="kpi"><span>差距</span><strong class="${cls(distance || 0)}">${distanceText}</strong></div>
        <div class="kpi"><span>信号</span><strong class="${sideClass(signalSide)}">${safe(signalSide)}</strong></div>
      </div>
      <div class="quote-strip">
        <div class="quote-row"><span>Up 买/卖</span><strong>${quoteText(up)}</strong></div>
        <div class="quote-row"><span>Down 买/卖</span><strong>${quoteText(down)}</strong></div>
        <div class="quote-row"><span>配对成本</span><strong>${pairCostText}</strong></div>
        <div class="quote-row"><span>退出 bid</span><strong>${pairBidText}</strong></div>
      </div>
      <div class="market-foot">
        <div class="foot-line"><span>市场</span><strong title="${safe(marketQuestion)}">${safe(marketQuestion)}</strong></div>
        <div class="foot-line"><span>原因</span><strong title="${safe(signalReason)}">${safe(signalReason)}</strong></div>
        <div class="foot-line"><span>配对</span><strong title="${safe(pairEvent)}">${safe(pairEvent)}</strong></div>
        <div class="foot-line"><span>状态</span><strong title="${safe(websocketText)}">${safe(websocketText)}</strong></div>
        <div class="foot-line"><span>更新</span><strong title="${safe(chainlinkTime)}">${safe(chainlinkTime)}</strong></div>
      </div>
    </article>
  `;
}

function quoteText(row) {
  const bid = row?.best_bid == null ? "-" : number.format(Number(row.best_bid));
  const ask = row?.best_ask == null ? "-" : number.format(Number(row.best_ask));
  return `${bid} / ${ask}`;
}

function paginateMeta(total, page) {
  const safeTotal = Math.max(0, Number(total) || 0);
  const totalPages = safeTotal > 0 ? Math.ceil(safeTotal / TABLE_PAGE_SIZE) : 0;
  const maxPage = Math.max(1, totalPages);
  const currentPage = Math.min(Math.max(1, Number(page) || 1), maxPage);
  const start = safeTotal > 0 ? (currentPage - 1) * TABLE_PAGE_SIZE : 0;
  return {
    total: safeTotal,
    totalPages,
    currentPage,
    displayPage: safeTotal > 0 ? currentPage : 0,
    start,
    end: start + TABLE_PAGE_SIZE,
  };
}

function renderOpenTrades(rows, scope = openDataScope, options = {}) {
  if (!hasSeparatePaperLedger(scope) && (isExperimentAggregateScope(scope) || isExperimentVariantScope(scope)) && strategyTablesLoading && !strategyTables) {
    ids.openCount.textContent = "加载中";
    if (!options.force && isOpenInteractionActive()) {
      pendingOpenRender = true;
      return;
    }
    renderTradeTable("open", [], experimentOpenFields, ids.openTradesHead, ids.openTrades, experimentFieldKeys("open"));
    lastOpenRenderedScope = scope;
    lastOpenRenderedCount = 0;
    return;
  }
  ids.openCount.textContent = isExperimentAggregateScope(scope) ? `${rows.length} / ${strategyExperimentVariants().length}组` : rows.length;
  const renderKey = openRenderKey(rows, scope);
  if (!options.force && renderKey === lastOpenRenderKey) return;
  const shouldClearStaleOpenRows = rows.length === 0 && (scope !== lastOpenRenderedScope || lastOpenRenderedCount > 0);
  if (!options.force && !shouldClearStaleOpenRows && isOpenInteractionActive()) {
    pendingOpenRender = true;
    return;
  }
  pendingOpenRender = false;
  lastOpenRenderKey = renderKey;
  lastOpenRenderedScope = scope;
  lastOpenRenderedCount = rows.length;
  const tableWrap = openTableWrap();
  const scrollTop = tableWrap ? tableWrap.scrollTop : 0;
  const scrollLeft = tableWrap ? tableWrap.scrollLeft : 0;
  const fields = isMainScope(scope) ? openTradeFields : scopedOpenFields;
  const selected = isFirstStrongScope(scope) ? ["combo","round_id","opened_at","side","entry_price","stake","position_state"]
    : isMainScope(scope) ? selectedFields.open : experimentFieldKeys("open");
  renderTradeTable("open", rows, fields, ids.openTradesHead, ids.openTrades, selected);
  if (tableWrap) {
    tableWrap.scrollTop = Math.min(scrollTop, Math.max(0, tableWrap.scrollHeight - tableWrap.clientHeight));
    tableWrap.scrollLeft = Math.min(scrollLeft, Math.max(0, tableWrap.scrollWidth - tableWrap.clientWidth));
  }
}

function renderRecentOrders(rows, options = {}) {
  const scope = options.scope || orderDataScope;
  const meta = options.meta || (isExperimentAggregateScope(scope) ? strategyTables?.recent_orders_meta || {} : orderMeta);
  const total = Number(meta.total || rows.length || 0);
  const loaded = rows.length;
  const pagination = paginateMeta(total, orderPage);
  if (pagination.currentPage !== orderPage) orderPage = pagination.currentPage;
  const pageRows = rows.slice(pagination.start, pagination.end);
  ids.orderCount.textContent = total > loaded ? `${loaded} / ${total}` : `${loaded}`;
  ids.orderPageInfo.textContent = `${scopeLabel(scope)} · 第 ${pagination.displayPage} / ${pagination.totalPages} 页 · 共 ${total} 条`;
  if (isFirstStrongScope(scope)) {
    ids.orderPageInfo.textContent += window.FirstStrongPaper.snapshot
      ? ` · 最近 80 笔内筛选 / 累计提交 ${window.FirstStrongPaper.snapshot.account.submitted} 笔`
      : " · 等待独立账本";
  }
  ids.orderPrevPage.disabled = pagination.totalPages === 0 || pagination.currentPage <= 1;
  ids.orderNextPage.disabled = pagination.totalPages === 0 || pagination.currentPage >= pagination.totalPages;
  updateOrderActionButtons(rows);
  const renderKey = orderRenderKey(rows, scope, meta);
  if (!options.force && renderKey === lastOrderRenderKey) return;
  if (!options.force && isOrderInteractionActive()) {
    pendingOrderRender = true;
    return;
  }
  pendingOrderRender = false;
  lastOrderRenderKey = renderKey;
  const tableWrap = orderTableWrap();
  const scrollTop = tableWrap ? tableWrap.scrollTop : 0;
  const scrollLeft = tableWrap ? tableWrap.scrollLeft : 0;
  const fields = isMainScope(scope) ? recentOrderFields : scopedOrderFields;
  const selected = isFirstStrongScope(scope) ? ["created_at","round_id","side","status","limit_price","cash_spent","fee"]
    : isMainScope(scope) ? selectedFields.order : isExitSettleScope(scope)
    ? ["detail_toggle", ...experimentFieldKeys("order")] : experimentFieldKeys("order");
  renderTradeTable("order", pageRows, fields, ids.recentOrdersHead, ids.recentOrders, selected);
  if (tableWrap) {
    tableWrap.scrollTop = Math.min(scrollTop, Math.max(0, tableWrap.scrollHeight - tableWrap.clientHeight));
    tableWrap.scrollLeft = Math.min(scrollLeft, Math.max(0, tableWrap.scrollWidth - tableWrap.clientWidth));
  }
}

function renderRecentTrades(rows, options = {}) {
  const scope = options.scope || recentDataScope;
  const meta = options.meta || (isExperimentAggregateScope(scope) ? strategyTables?.recent_trades_meta || {} : recentMeta);
  const summary = options.summary || (isExperimentAggregateScope(scope) ? strategyTables?.recent_trades_summary || {} : recentSummary);
  if (recentLoading) {
    renderRecentSkeleton();
    return;
  }
  const total = Number(meta.total || rows.length || 0);
  const loaded = rows.length;
  const pagination = paginateMeta(total, recentPage);
  if (pagination.currentPage !== recentPage) recentPage = pagination.currentPage;
  const pageRows = rows.slice(pagination.start, pagination.end);
  const filtered = recentFilterActive();
  ids.tradeCount.textContent = total > loaded ? `${loaded} / ${total}` : `${loaded}`;
  ids.recentPageInfo.textContent = `${scopeLabel(scope)} · ${filtered ? "范围" : "最近"} · 第 ${pagination.displayPage} / ${pagination.totalPages} 页 · 共 ${total} 条`;
  if (isFirstStrongScope(scope)) {
    ids.recentPageInfo.textContent += window.FirstStrongPaper.snapshot
      ? ` · 最近 80 笔内筛选 / 累计结算 ${window.FirstStrongPaper.snapshot.account.settled} 笔`
      : " · 等待独立账本";
  }
  ids.recentPrevPage.disabled = pagination.totalPages === 0 || pagination.currentPage <= 1;
  ids.recentNextPage.disabled = pagination.totalPages === 0 || pagination.currentPage >= pagination.totalPages;
  renderRecentSummary(summary, scope);
  const renderKey = recentRenderKey(rows, scope, meta, summary);
  if (renderKey === lastRecentRenderKey) return;
  lastRecentRenderKey = renderKey;
  const fields = isMainScope(scope) ? recentTradeFields : scopedRecentFields;
  const selected = isFirstStrongScope(scope) ? ["opened_at","settled_at","round_id","side","status","stake","entry_price","payout","pnl","settlement_source_label"]
    : isMainScope(scope) ? selectedFields.recent : experimentFieldKeys("recent");
  renderTradeTable("recent", pageRows, fields, ids.recentTradesHead, ids.recentTrades, selected);
  applyRecentContentTransition();
}

function renderRecentSkeleton() {
  ids.tradeCount.textContent = "加载中";
  ids.recentPageInfo.textContent = "正在加载交易记录";
  ids.recentPrevPage.disabled = true;
  ids.recentNextPage.disabled = true;
  renderRecentSummarySkeleton();
  ids.recentTradesHead.innerHTML = `
    <tr>
      ${Array.from({ length: 8 }, (_, index) => `<th><span class="skeleton skeleton-head skeleton-w-${(index % 4) + 1}"></span></th>`).join("")}
    </tr>
  `;
  ids.recentTrades.innerHTML = Array.from({ length: RECENT_SKELETON_ROWS }, (_, rowIndex) => `
    <tr class="recent-skeleton-row">
      ${Array.from({ length: 8 }, (_, colIndex) => `
        <td><span class="skeleton skeleton-cell skeleton-w-${((rowIndex + colIndex) % 4) + 1}"></span></td>
      `).join("")}
    </tr>
  `).join("");
  lastRecentRenderKey = "recent-loading";
}

function renderRecentSummarySkeleton() {
  if (!ids.recentSummary) return;
  ids.recentSummary.innerHTML = Array.from({ length: 9 }, (_, index) => `
    <div class="recent-summary-item skeleton-summary-item">
      <span class="skeleton skeleton-label skeleton-w-${(index % 3) + 1}"></span>
      <strong><span class="skeleton skeleton-value skeleton-w-${(index % 4) + 1}"></span></strong>
    </div>
  `).join("");
}

function setRecentLoading(loading) {
  recentLoading = Boolean(loading);
  if (recentLoading) {
    if (recentTransitionTimer) {
      window.clearTimeout(recentTransitionTimer);
      recentTransitionTimer = null;
    }
    ids.recentSummary?.classList.remove("recent-content-enter");
    ids.recentTradesHead?.classList.remove("recent-content-enter");
    ids.recentTrades?.classList.remove("recent-content-enter");
    renderRecentSkeleton();
  }
}

function applyRecentContentTransition() {
  ids.recentSummary?.classList.remove("recent-content-enter");
  ids.recentTradesHead?.classList.remove("recent-content-enter");
  ids.recentTrades?.classList.remove("recent-content-enter");
  void ids.recentTrades.offsetWidth;
  ids.recentSummary?.classList.add("recent-content-enter");
  ids.recentTradesHead?.classList.add("recent-content-enter");
  ids.recentTrades?.classList.add("recent-content-enter");
  if (recentTransitionTimer) window.clearTimeout(recentTransitionTimer);
  recentTransitionTimer = window.setTimeout(() => {
    ids.recentSummary?.classList.remove("recent-content-enter");
    ids.recentTradesHead?.classList.remove("recent-content-enter");
    ids.recentTrades?.classList.remove("recent-content-enter");
    recentTransitionTimer = null;
  }, 260);
}

function renderRecentSummary(summary, scope = recentDataScope) {
  if (!ids.recentSummary) return;
  if (isFirstStrongScope(scope) && !window.FirstStrongPaper.snapshot) {
    ids.recentSummary.textContent = window.FirstStrongPaper.reason;
    return;
  }
  const data = summary || {};
  const sourceText = `官 ${Number(data.official_count || 0)} / 兜 ${Number(data.chainlink_count || 0)} / 平 ${Number(data.early_exit_count || 0)}`;
  const items = [
    ["范围", scopeLabel(scope)],
    ["交易", `${Number(data.total_count || 0)} 笔`],
    ["已结算", `${Number(data.settled_count || 0)} 笔`],
    ["总盈亏", fmtSignedMoneyCell(data.total_pnl)],
    ["ROI", fmtSignedPctCell(data.roi_pct)],
    ["胜率", `${fmtPctCell(data.win_rate)} (${Number(data.win_count || 0)}/${Number(data.loss_count || 0)})`],
    ["累计投入", fmtMoneyCell(data.settled_stake)],
    ["回款", fmtMoneyCell(data.total_payout)],
    ["来源", sourceText],
  ];
  ids.recentSummary.innerHTML = items.map(([label, value]) => `
    <div class="recent-summary-item">
      <span>${safe(label)}</span>
      <strong>${value}</strong>
    </div>
  `).join("");
}

function recentRenderKey(rows, scope = recentDataScope, meta = recentMeta, summary = recentSummary) {
  const idsKey = rows.map((row) => [
    row.variant_id || row.account_scope || "main",
    row.id,
    row.status || "",
    row.status_display || "",
    row.status_label || "",
    row.settlement_pending ? "pending" : "",
    row.side || "",
    row.entry_price ?? "",
    row.shares ?? "",
    row.stake ?? "",
    row.payout ?? "",
    row.pnl ?? "",
    row.return_pct ?? "",
    row.outcome || "",
    row.official_outcome || "",
    row.settlement_source || "",
    row.settled_at || "",
    row.closed_at || "",
    row.reason || "",
  ].join(":")).join(",");
  return [
    scope,
    idsKey,
    (isMainScope(scope) ? selectedFields.recent : experimentFieldKeys("recent")).join(","),
    recentPage,
    meta.loaded,
    meta.total,
    meta.has_more,
    meta.start_at || "",
    meta.end_at || "",
    summary?.total_pnl ?? "",
  ].join("|");
}

function openRenderKey(rows, scope = openDataScope) {
  const selected = isMainScope(scope) ? selectedFields.open : experimentFieldKeys("open");
  const leftBucket = selected.includes("left") ? Math.floor(Date.now() / 1000) : "";
  const rowsKey = rows.map((row) => [
    row.variant_id || row.account_scope || "main",
    row.id,
    row.status || "",
    row.position_state || "",
    row.position_state_label || "",
    row.settlement_pending ? "pending" : "",
    row.side || "",
    row.shares ?? "",
    row.current_bid ?? "",
    row.current_ask ?? "",
    row.exit_value ?? "",
    row.unrealized_pnl ?? "",
    row.unrealized_roi_pct ?? "",
    row.pending_live_sell_order_id || "",
    row.reason || "",
  ].join(":")).join(",");
  return [scope, rowsKey, selected.join(","), rows.length, leftBucket].join("|");
}

function orderRenderKey(rows, scope = orderDataScope, meta = orderMeta) {
  const expandedFills = expandedOrderId ? orderFillCache.get(scope + ":" + expandedOrderId) || [] : [];
  const rowsKey = rows.map((row) => [
    row.variant_id || "main",
    row.id,
    row.status,
    row.updated_at || "",
    row.remaining_cash ?? "",
    row.filled_shares ?? "",
    row.avg_fill_price ?? "",
    row.cash_spent ?? "",
    row.fee ?? "",
    row.fill_count ?? "",
    row.reason || "",
  ].join(":")).join(",");
  return [
    scope,
    rowsKey,
    (isMainScope(scope) ? selectedFields.order : experimentFieldKeys("order")).join(","),
    orderPage,
    meta.loaded,
    meta.total,
    meta.has_more,
    meta.status_filter,
    expandedOrderId || "",
    loadingOrderId || "",
    expandedFills.length,
  ].join("|");
}

function tableRoot(kind) {
  if (kind === "open") return ids.openTrades.closest(".panel") || ids.openTrades;
  if (kind === "order") return ids.recentOrders.closest(".panel") || ids.recentOrders;
  return null;
}

function tableWrap(kind) {
  if (kind === "open") return ids.openTrades.closest(".table-wrap");
  if (kind === "order") return ids.recentOrders.closest(".order-table-wrap") || ids.recentOrders.closest(".table-wrap");
  return null;
}

function liveCopyRoot(kind) {
  if (kind === "gate") return ids.liveGateStatus;
  if (kind === "terminal") return ids.liveTerminalLines?.closest(".live-terminal") || ids.liveTerminalLines;
  if (kind === "market-terminal") return ids.marketLlmTerminalLines?.closest(".market-llm-terminal") || ids.marketLlmTerminalLines;
  return null;
}

function orderRoot() {
  return tableRoot("order");
}

function orderTableWrap() {
  return tableWrap("order");
}

function openTableWrap() {
  return tableWrap("open");
}

function nodeInside(root, node) {
  if (!root || !node) return false;
  const element = node.nodeType === 1 ? node : node.parentElement;
  return Boolean(element && root.contains(element));
}

function tableSelectionActive(kind) {
  const selection = window.getSelection ? window.getSelection() : null;
  if (!selection || selection.isCollapsed || !selection.toString().trim()) return false;
  const root = tableRoot(kind);
  return nodeInside(root, selection.anchorNode) || nodeInside(root, selection.focusNode);
}

function liveCopySelectionActive(kind) {
  const selection = window.getSelection ? window.getSelection() : null;
  if (!selection || selection.isCollapsed || !selection.toString().trim()) return false;
  const root = liveCopyRoot(kind);
  return nodeInside(root, selection.anchorNode) || nodeInside(root, selection.focusNode);
}

function isTableInteractionActive(kind) {
  const root = tableRoot(kind);
  const active = document.activeElement;
  if (Date.now() < (tableInteractionHoldUntil[kind] || 0)) return true;
  if (!root) return false;
  if (active && active !== document.body && root.contains(active)) return true;
  return tableSelectionActive(kind);
}

function markTableInteraction(kind) {
  tableInteractionHoldUntil[kind] = Date.now() + TABLE_INTERACTION_HOLD_MS;
}

function isLiveCopyInteractionActive(kind) {
  const root = liveCopyRoot(kind);
  const active = document.activeElement;
  if (Date.now() < (liveCopyHoldUntil[kind] || 0)) return true;
  if (!root) return false;
  if (active && active !== document.body && root.contains(active)) return true;
  return liveCopySelectionActive(kind);
}

function markLiveCopyInteraction(kind) {
  liveCopyHoldUntil[kind] = Date.now() + LIVE_COPY_HOLD_MS;
}

function orderSelectionActive() {
  return tableSelectionActive("order");
}

function isOrderInteractionActive() {
  return isTableInteractionActive("order");
}

function isOpenInteractionActive() {
  return isTableInteractionActive("open");
}

function currentOpenRows() {
  return scopedOpenRows(openDataScope, latestStatus);
}

function currentOrderRows() {
  if (isExperimentAggregateScope(orderDataScope)) return strategyTables?.recent_orders || [];
  if (orderRows.length) return orderRows;
  return latestStatus?.recent_orders || [];
}

function flushPendingOpenRender() {
  if (!pendingOpenRender || isOpenInteractionActive()) return;
  renderOpenTrades(currentOpenRows(), openDataScope, { force: true });
}

function flushPendingOrderRender() {
  if (!pendingOrderRender || isOrderInteractionActive()) return;
  renderRecentOrders(currentOrderRows(), { force: true });
}

function flushPendingLiveGateRender() {
  if (!pendingLiveGateRender || isLiveCopyInteractionActive("gate")) return;
  renderLiveGateStatus(pendingLiveGateData || latestStatus?.runtime?.live_trading || {});
}

function flushPendingLiveTerminalRender() {
  if (!pendingLiveTerminalRender || isLiveCopyInteractionActive("terminal")) return;
  renderLiveTerminal();
}

function flushPendingMarketTerminalRender() {
  if (!pendingMarketTerminalRender || isLiveCopyInteractionActive("market-terminal")) return;
  renderMarketLlmTerminal();
}

function flushPendingTableRenders() {
  flushPendingOpenRender();
  flushPendingOrderRender();
}

function scheduleProtectedTableFlush() {
  window.setTimeout(flushPendingTableRenders, 120);
  window.setTimeout(flushPendingTableRenders, TABLE_INTERACTION_HOLD_MS + 80);
}

function flushPendingLiveCopyRenders() {
  flushPendingLiveGateRender();
  flushPendingLiveTerminalRender();
  flushPendingMarketTerminalRender();
}

function scheduleProtectedLiveCopyFlush() {
  window.setTimeout(flushPendingLiveCopyRenders, 120);
  window.setTimeout(flushPendingLiveCopyRenders, LIVE_COPY_HOLD_MS + 80);
}

function bindProtectedTableInteraction(kind) {
  const root = tableRoot(kind);
  if (!root) return;
  const mark = () => markTableInteraction(kind);
  root.addEventListener("pointerdown", mark, true);
  root.addEventListener("mousedown", mark, true);
  root.addEventListener("copy", mark, true);
  root.addEventListener("keydown", (event) => {
    if (event.key === "Shift" || event.key.startsWith("Arrow") || event.ctrlKey || event.metaKey) {
      mark();
    }
  }, true);
}

function bindProtectedLiveCopyInteraction(kind) {
  const root = liveCopyRoot(kind);
  if (!root) return;
  const mark = () => markLiveCopyInteraction(kind);
  root.addEventListener("pointerdown", mark, true);
  root.addEventListener("mousedown", mark, true);
  root.addEventListener("copy", mark, true);
  root.addEventListener("keydown", (event) => {
    if (event.key === "Shift" || event.key.startsWith("Arrow") || event.ctrlKey || event.metaKey) {
      mark();
    }
  }, true);
}

function orderToggleText(row) {
  const count = Number(row.fill_count || 0);
  if (!count) return "-";
  if (loadingOrderId === row.id) return "加载中";
  return expandedOrderId === row.id ? "收起" : "展开";
}

function canCancelOrder(row) {
  if (row?.account_scope === "strategy_experiment" || row?.account_scope === "live" || row?.account_scope === "live_paper") return false;
  return row?.status === "RESTING" || row?.status === "PARTIAL_RESTING";
}

function liveSellButton(row) {
  if (row?.account_scope !== "live" || row?.status !== "OPEN") return "-";
  if (row?.settlement_pending) {
    return `<button class="table-action live-sell-button" type="button" disabled title="市场已结束，等待官方结算">等待结算</button>`;
  }
  if (row?.pending_live_sell_order_id) {
    return `<button class="table-action live-sell-button" type="button" disabled title="等待官方确认卖出订单">卖出确认中</button>`;
  }
  return `<button class="table-action live-sell-button" type="button" data-live-sell-trade-id="${safe(row.id)}">卖出</button>`;
}

function statusWithLabel(status, label) {
  const raw = String(status || "").trim();
  if (!raw) return "-";
  return label ? `${safe(raw)}(${safe(label)})` : safe(raw);
}

function positionStateText(row) {
  const raw = row?.position_state || row?.status_display || row?.status || "";
  const label = row?.position_state_label || row?.status_label || TRADE_STATUS_LABELS[raw] || "";
  return statusWithLabel(raw, label);
}

function tradeStatusText(row) {
  const raw = row?.status_display || row?.position_state || row?.status || "";
  const label = row?.status_label || row?.position_state_label || TRADE_STATUS_LABELS[raw] || "";
  return statusWithLabel(raw, label);
}

function endedPositionCell(row, fallback = "已结束") {
  if (!row?.settlement_pending) return null;
  return `<span class="muted">${safe(fallback)}</span>`;
}

function positionNumberCell(row, key, digits = 4) {
  return endedPositionCell(row) || fmtNumberCell(row?.[key], digits);
}

function positionMoneyCell(row, key) {
  return endedPositionCell(row, "等待结算") || fmtMoneyCell(row?.[key]);
}

function positionSignedMoneyCell(row, key) {
  return endedPositionCell(row, "等待结算") || fmtSignedMoneyCell(row?.[key]);
}

function positionSignedPctCell(row, key) {
  return endedPositionCell(row, "等待结算") || fmtSignedPctCell(row?.[key]);
}

function positionSignedBpsCell(row, key) {
  return endedPositionCell(row, "等待结算") || fmtSignedBpsCell(row?.[key]);
}

function orderStatusText(status) {
  const raw = String(status || "").trim();
  if (!raw) return "-";
  const label = ORDER_STATUS_LABELS[raw];
  return statusWithLabel(raw, label);
}

function isCurrentMarketOrder(row) {
  const currentIds = [activeMarket?.round_id, activeMarket?.slug].filter(Boolean).map(String);
  return currentIds.includes(String(row?.round_id || ""));
}

function cancelableOrderCount(rows, scope) {
  const activeRows = (rows || []).filter(canCancelOrder);
  if (scope === "current_market") return activeRows.filter(isCurrentMarketOrder).length;
  return activeRows.length;
}

function updateOrderActionButtons(rows) {
  if (!isMainScope(orderDataScope)) {
    ids.cancelCurrentOrders.disabled = true;
    ids.cancelAllOrders.disabled = true;
    return;
  }
  const reservedCash = Number(latestStatus?.metrics?.reserved_cash || 0);
  const hasReservedCash = reservedCash > 0.000001;
  ids.cancelCurrentOrders.disabled = !activeMarket || (!hasReservedCash && cancelableOrderCount(rows, "current_market") === 0);
  ids.cancelAllOrders.disabled = !hasReservedCash && cancelableOrderCount(rows, "all") === 0;
}

function orderCancelButton(row) {
  if (row?.account_scope === "strategy_experiment") return "-";
  if (!canCancelOrder(row)) return "-";
  return `<button class="table-action" type="button" data-cancel-order-id="${safe(row.id)}">取消</button>`;
}

function renderOrderFillRow(row, colspan) {
  if (expandedOrderId !== row.id) return "";
  const fills = orderFillCache.get(orderDataScope + ":" + row.id) || [];
  const body = loadingOrderId === row.id
    ? `<div class="order-fill-empty">加载逐档成交...</div>`
    : orderFillsHtml(fills);
  return `
    <tr class="order-detail-row">
      <td colspan="${Math.max(1, colspan)}">${body}</td>
    </tr>
  `;
}

function orderFillsHtml(fills) {
  if (!fills.length) return `<div class="order-fill-empty">暂无逐档成交</div>`;
  return `
    <div class="order-fill-grid">
      ${fills.map((fill) => `
        <div class="order-fill-item">
          <span>#${safe(fill.level_index)}</span>
          <strong>${fmtNumberCell(fill.price, 4)}</strong>
          <span>${fmtNumberCell(fill.shares, 6)} 份</span>
          <span>${fmtMoneyCell(fill.cash_spent)}</span>
          <span>fee ${fmtMoneyCell(fill.fee)}</span>
        </div>
      `).join("")}
    </div>
  `;
}

function renderTradeTable(kind, rows, fields, headEl, bodyEl, selectedOverride = null) {
  const selected = selectedOverride || selectedFields[kind];
  const visibleFields = fields.filter((field) => selected.includes(field.key));
  headEl.innerHTML = `<tr>${visibleFields.map((field) => `<th>${safe(field.label)}</th>`).join("")}</tr>`;
  if (!rows.length) {
    const scope = kind === "open" ? openDataScope : kind === "order" ? orderDataScope : recentDataScope;
    const emptyText = isFirstStrongScope(scope) && !window.FirstStrongPaper.snapshot ? window.FirstStrongPaper.reason
      : kind === "open" ? "暂无持仓" : kind === "order" ? "暂无订单" : "暂无交易";
    bodyEl.innerHTML = `<tr><td class="empty" colspan="${Math.max(1, visibleFields.length)}">${safe(emptyText)}</td></tr>`;
    return;
  }
  bodyEl.innerHTML = rows.map((row) => {
    const experimentOrder = kind === "order" && row.account_scope === "strategy_experiment" && row.variant_id !== EXIT_SETTLE_ID;
    return `
    <tr${kind === "order" && !experimentOrder ? ` data-order-id="${safe(row.id)}"` : ""}>
      ${visibleFields.map((field) => `<td class="${field.cellClass || ""}">${field.render(row)}</td>`).join("")}
    </tr>
    ${kind === "order" && !experimentOrder ? renderOrderFillRow(row, visibleFields.length) : ""}
  `;
  }).join("");
}

function initFieldOptions() {
  renderFieldOptions("open", openTradeFields, ids.openFieldOptions);
  renderFieldOptions("order", recentOrderFields, ids.orderFieldOptions);
  renderFieldOptions("recent", recentTradeFields, ids.recentFieldOptions);
  renderFieldOptions("marketPaperOrder", marketPaperOrderFields, ids.marketPaperOrderFieldOptions);
}

function renderFieldOptions(kind, fields, container) {
  if (!container) return;
  container.innerHTML = fields.map((field) => {
    const checked = selectedFields[kind].includes(field.key) ? "checked" : "";
    return `
      <label>
        <input type="checkbox" data-kind="${kind}" data-field="${field.key}" ${checked}>
        <span>${safe(field.label)}</span>
      </label>
    `;
  }).join("");
  container.addEventListener("change", (event) => {
    const input = event.target;
    if (!(input instanceof HTMLInputElement)) return;
    const key = input.dataset.field;
    if (!key) return;
    const next = new Set(selectedFields[kind]);
    if (input.checked) next.add(key);
    else next.delete(key);
    if (!next.size) {
      input.checked = true;
      next.add(key);
    }
    selectedFields[kind] = fields.filter((field) => next.has(field.key)).map((field) => field.key);
    localStorage.setItem(FIELD_STORAGE_KEYS[kind], JSON.stringify(selectedFields[kind]));
    console.info("[table] 字段配置已更新", { kind, fields: selectedFields[kind] });
    if (kind === "open") lastOpenRenderKey = "";
    if (kind === "recent") lastRecentRenderKey = "";
    if (kind === "order") lastOrderRenderKey = "";
    if (kind === "marketPaperOrder") {
      renderMarketPaperOrders(marketScoutState?.paper_orders || [], marketScoutState?.paper_orders_meta || {});
      return;
    }
    renderAll(latestStatus, { forceOpen: kind === "open", forceOrder: kind === "order" });
  });
}

function loadSelectedFields(kind, fields, defaults) {
  try {
    const raw = localStorage.getItem(FIELD_STORAGE_KEYS[kind]);
    const parsed = raw ? JSON.parse(raw) : null;
    const allowed = new Set(fields.map((field) => field.key));
    const selected = Array.isArray(parsed) ? parsed.filter((key) => allowed.has(key)) : [];
    return selected.length ? selected : defaults.filter((key) => allowed.has(key));
  } catch (_) {
    return defaults;
  }
}

function safe(value) {
  if (value === null || value === undefined || value === "") return "-";
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function marketLinkCell(row) {
  const label = String(row?.round_id || "").trim();
  if (!label) return "-";
  const href = officialMarketUrl(row);
  if (!href) return safe(label);
  return `<a class="market-link" href="${safe(href)}" target="_blank" rel="noopener" title="打开 Polymarket 官方市场页">${safe(label)}</a>`;
}

function officialMarketUrl(row) {
  // 市场链接优先走 Polymarket 的 market 跳转入口，避免历史 event URL 路由过期导致 404。
  const slug = String(row?.round_id || "").trim();
  if (/^[a-z0-9][a-z0-9-]*$/i.test(slug)) {
    return `https://polymarket.com/market/${encodeURIComponent(slug)}`;
  }
  return safeHttpUrl(row?.url);
}

function safeHttpUrl(value) {
  const text = String(value || "").trim();
  if (!text) return null;
  try {
    const parsed = new URL(text);
    if (parsed.protocol !== "https:" && parsed.protocol !== "http:") return null;
    return parsed.href;
  } catch (_) {
    return null;
  }
}

function fmtMoneyCell(value) {
  const parsed = toNumber(value);
  return parsed == null ? "-" : money.format(parsed);
}

function fmtSignedMoneyCell(value) {
  const parsed = toNumber(value);
  if (parsed == null) return "-";
  return `<span class="${cls(parsed)}">${money.format(parsed)}</span>`;
}

function marketValuationTitle(row, key) {
  if (["current_bid", "current_ask", "exit_value", "unrealized_pnl", "unrealized_roi_pct"].includes(key)) {
    if (row?.valuation_error) return row.valuation_error;
    if (row?.valuation_source) {
      return `按当前盘口估值，来源 ${row.valuation_source}`;
    }
    return "未结算持仓按当前买一价估值";
  }
  if (key === "max_payout") return "最大回款 = 成交份额 * 1.00";
  if (key === "max_profit") return "最大盈利 = 最大回款 - 已投入现金";
  if (key === "max_loss") return "最大亏损 = 已投入现金";
  return "";
}

function fmtMarketMoneyCell(row, key) {
  const parsed = toNumber(row?.[key]);
  const title = marketValuationTitle(row, key);
  if (parsed == null) return `<span class="market-money is-empty" title="${safe(title)}">-</span>`;
  return `<span class="market-money" title="${safe(title)}">${money.format(parsed)}</span>`;
}

function fmtMarketSignedMoneyCell(row, key) {
  const parsed = toNumber(row?.[key]);
  const title = marketValuationTitle(row, key);
  if (parsed == null) return `<span class="market-money is-empty" title="${safe(title)}">-</span>`;
  return `<span class="market-money ${cls(parsed)}" title="${safe(title)}">${parsed > 0 ? "+" : ""}${money.format(parsed)}</span>`;
}

function fmtMarketSignedPctCell(row, key) {
  const parsed = toNumber(row?.[key]);
  const title = marketValuationTitle(row, key);
  if (parsed == null) return `<span class="market-money is-empty" title="${safe(title)}">-</span>`;
  return `<span class="market-money ${cls(parsed)}" title="${safe(title)}">${parsed > 0 ? "+" : ""}${new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 }).format(parsed)}%</span>`;
}

function fmtMarketNumberCell(row, key, digits = 4) {
  const parsed = toNumber(row?.[key]);
  const title = marketValuationTitle(row, key);
  if (parsed == null) return `<span class="market-money is-empty" title="${safe(title)}">-</span>`;
  return `<span class="market-money" title="${safe(title)}">${new Intl.NumberFormat("en-US", { maximumFractionDigits: digits }).format(parsed)}</span>`;
}

function fmtNumberCell(value, digits = 4) {
  const parsed = toNumber(value);
  if (parsed == null) return "-";
  return new Intl.NumberFormat("en-US", { maximumFractionDigits: digits }).format(parsed);
}

function fmtPctCell(value) {
  const parsed = toNumber(value);
  if (parsed == null) return "-";
  return `${new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 }).format(parsed)}%`;
}

function fmtSignedPctCell(value) {
  const parsed = toNumber(value);
  if (parsed == null) return "-";
  return `<span class="${cls(parsed)}">${new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 }).format(parsed)}%</span>`;
}

function fmtSignedBpsCell(value) {
  const parsed = toNumber(value);
  if (parsed == null) return "-";
  return `<span class="${cls(parsed)}">${new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 }).format(parsed)} bps</span>`;
}

function fmtDateTimeCell(seconds) {
  if (!seconds) return "-";
  return safe(new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false }));
}

function drawChart(points) {
  const canvas = ids.chart;
  const ctx = canvas.getContext("2d");
  const ratio = window.devicePixelRatio || 1;
  const width = canvas.clientWidth || 680;
  const height = canvas.clientHeight || 190;
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  ctx.scale(ratio, ratio);
  ctx.clearRect(0, 0, width, height);
  ctx.fillStyle = "#181c20";
  ctx.fillRect(0, 0, width, height);
  const settlementCurve = hasSeparatePaperLedger(accountScope);
  if (settlementCurve && !points.length) {
    ids.chartTooltip.hidden = true;
    return;
  }
  const initialBalance = chartInitialBalance();
  const rows = points.length ? points : [{
    cash_balance: initialBalance,
    open_risk: 0,
    realized_pnl: 0,
    total_equity: initialBalance,
    total_pnl: 0,
    created_at: Date.now() / 1000,
  }];
  const padX = 24;
  const padRight = 14;
  const padTop = 2;
  const liveWalletChart = Boolean(window.ManagedLiveUI?.active(latestStatus));
  const datedAxis = liveWalletChart || settlementCurve;
  const padBottom = datedAxis ? 25 : 2;
  const values = rows.map((p) => p.total_equity);
  const min = Math.min(...values, initialBalance);
  const max = Math.max(...values, initialBalance);
  const span = Math.max(1, max - min);
  const minTs = rows[0]?.created_at || Date.now() / 1000;
  const maxTs = rows[rows.length - 1]?.created_at || minTs;
  const timeSpan = Math.max(1, maxTs - minTs);
  const graphWidth = Math.max(1, width - padX - padRight);
  const graphHeight = Math.max(1, height - padTop - padBottom);
  const chartPoints = rows.map((row) => ({
    x: padX + ((row.created_at - minTs) / timeSpan) * graphWidth,
    y: height - padBottom - ((row.total_equity - min) / span) * graphHeight,
    data: row,
  }));

  ctx.strokeStyle = "#323a42";
  ctx.lineWidth = 1;
  for (let i = 0; i < 4; i += 1) {
    const y = padTop + (graphHeight / 3) * i;
    ctx.beginPath();
    ctx.moveTo(padX, y);
    ctx.lineTo(width - padX, y);
    ctx.stroke();
  }

  if (initialBalance >= min && initialBalance <= max) {
    const zeroY = height - padBottom - ((initialBalance - min) / span) * graphHeight;
    ctx.strokeStyle = "rgba(244, 191, 80, 0.45)";
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ctx.moveTo(padX, zeroY);
    ctx.lineTo(width - padRight, zeroY);
    ctx.stroke();
    ctx.setLineDash([]);
  }

  if (chartPoints.length > 1) {
    const area = ctx.createLinearGradient(0, padTop, 0, height - padBottom);
    area.addColorStop(0, "rgba(99, 179, 255, 0.24)");
    area.addColorStop(1, "rgba(99, 179, 255, 0)");
    ctx.fillStyle = area;
    ctx.beginPath();
    ctx.moveTo(chartPoints[0].x, height - padBottom);
    ctx.lineTo(chartPoints[0].x, chartPoints[0].y);
    if (settlementCurve) drawSettlementPath(ctx, chartPoints);
    else drawSmoothChartPath(ctx, chartPoints, false);
    const lastPoint = chartPoints[chartPoints.length - 1];
    ctx.lineTo(lastPoint.x, height - padBottom);
    ctx.closePath();
    ctx.fill();
  }

  ctx.strokeStyle = "#63b3ff";
  ctx.lineWidth = 2;
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  ctx.beginPath();
  if (settlementCurve) {
    ctx.moveTo(chartPoints[0].x, chartPoints[0].y);
    drawSettlementPath(ctx, chartPoints);
  } else drawSmoothChartPath(ctx, chartPoints);
  ctx.stroke();

  if (chartPoints.length === 1) {
    ctx.fillStyle = "#63b3ff";
    ctx.beginPath();
    ctx.arc(chartPoints[0].x, chartPoints[0].y, 3, 0, Math.PI * 2);
    ctx.fill();
  }

  ctx.fillStyle = "#9aa7b1";
  ctx.font = "12px system-ui";
  ctx.fillText(money.format(max), padX, 13);
  ctx.fillText(money.format(min), padX, datedAxis ? height - padBottom - 4 : height - 5);
  if (datedAxis) {
    const ticks = width >= 600 ? 4 : 2;
    for (let i = 0; i <= ticks; i += 1) {
      const stamp = minTs + (maxTs - minTs) * i / ticks;
      const label = new Date(stamp * 1000).toLocaleString("zh-CN", {
        month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
      });
      ctx.textAlign = i === 0 ? "left" : i === ticks ? "right" : "center";
      ctx.fillText(label, padX + graphWidth * i / ticks, height - 5);
    }
    ctx.textAlign = "left";
  }

  const hoverPoint = chartHoverX == null ? null : nearestChartPoint(chartPoints, chartHoverX);
  if (hoverPoint) {
    drawChartHover(ctx, hoverPoint, padTop, height - padBottom);
    positionChartTooltip(hoverPoint);
  } else {
    ids.chartTooltip.hidden = true;
  }
}

function chartInitialBalance() {
  if (window.ManagedLiveUI?.active(latestStatus)) {
    if (hasSeparatePaperLedger(accountScope)) return 0;
    const rows = window.ManagedLiveUI.curve(latestStatus);
    return Number(rows[0]?.total_equity ?? window.ManagedLiveUI.state(latestStatus).wallet?.balance ?? 0);
  }
  const metrics = selectedAccountMetrics(latestStatus);
  return toNumber(metrics?.initial_balance)
    || toNumber(equityCurveMeta?.initial_balance)
    || toNumber(latestStatus?.settings?.initial_balance)
    || 100;
}

function buildChartRows(statusRows = []) {
  if (window.ManagedLiveUI?.active(latestStatus)) {
    return window.ManagedLiveUI.curve(latestStatus).map(row => normalizeEquityPoint(row, chartInitialBalance())).filter(Boolean);
  }
  const initialBalance = chartInitialBalance();
  if (isFirstStrongScope(accountScope)) {
    return downsampleEquityRows(window.FirstStrongPaper.curve.map(row => normalizeEquityPoint(row, initialBalance)), EQUITY_CURVE_MAX_POINTS);
  }
  const cutoff = isExitSettleScope(accountScope) ? 0 : Date.now() / 1000 - EQUITY_CURVE_DAYS * 24 * 60 * 60;
  const rowsByTime = new Map();
  for (const raw of equityCurveRows.concat(statusRows || [])) {
    const row = normalizeEquityPoint(raw, initialBalance);
    if (!row || row.created_at < cutoff) continue;
    rowsByTime.set(row.created_at.toFixed(3), row);
  }
  const rows = Array.from(rowsByTime.values()).sort((a, b) => a.created_at - b.created_at);
  return downsampleEquityRows(rows, EQUITY_CURVE_MAX_POINTS + 120);
}

function selectedAccountCurrentPoint(data = latestStatus) {
  if (hasSeparatePaperLedger(accountScope)) return null;
  if (window.ManagedLiveUI?.active(data)) return window.ManagedLiveUI.currentPoint(data);
  const metrics = selectedAccountMetrics(data);
  const totalEquity = toNumber(metrics?.total_equity);
  if (totalEquity == null) return null;
  const initialBalance = toNumber(metrics?.initial_balance) || chartInitialBalance();
  return {
    cash_balance: toNumber(metrics?.cash_balance) ?? totalEquity,
    open_risk: toNumber(metrics?.open_risk) ?? 0,
    realized_pnl: toNumber(metrics?.realized_pnl) ?? totalEquity - initialBalance,
    total_equity: totalEquity,
    total_pnl: toNumber(metrics?.total_pnl) ?? totalEquity - initialBalance,
    created_at: toNumber(data?.runtime?.last_tick_at) || Date.now() / 1000,
  };
}

function normalizeEquityPoint(row, initialBalance) {
  if (!row || typeof row !== "object") return null;
  const createdAt = toNumber(row.created_at);
  const totalEquity = toNumber(row.total_equity);
  if (createdAt == null || totalEquity == null) return null;
  const cashBalance = toNumber(row.cash_balance) ?? totalEquity;
  const openRisk = toNumber(row.open_risk) ?? 0;
  const realizedPnl = toNumber(row.realized_pnl) ?? totalEquity - initialBalance;
  const totalPnl = toNumber(row.total_pnl) ?? totalEquity - initialBalance;
  return {
    cash_balance: cashBalance,
    open_risk: openRisk,
    realized_pnl: realizedPnl,
    total_equity: totalEquity,
    total_pnl: totalPnl,
    created_at: createdAt,
  };
}

function downsampleEquityRows(rows, maxPoints) {
  if (rows.length <= maxPoints) return rows;
  const stride = Math.ceil(rows.length / Math.max(1, maxPoints - 1));
  const result = [];
  for (let index = 0; index < rows.length; index += stride) {
    result.push(rows[index]);
  }
  const last = rows[rows.length - 1];
  const limited = result.slice(0, maxPoints);
  if (limited[limited.length - 1] !== last) {
    if (limited.length >= maxPoints) limited[limited.length - 1] = last;
    else limited.push(last);
  }
  return limited;
}

function nearestChartPoint(points, x) {
  let nearest = points[0] || null;
  let nearestDistance = nearest ? Math.abs(nearest.x - x) : Infinity;
  for (const point of points) {
    const distance = Math.abs(point.x - x);
    if (distance < nearestDistance) {
      nearest = point;
      nearestDistance = distance;
    }
  }
  return nearest;
}

function drawChartHover(ctx, point, top, bottom) {
  ctx.strokeStyle = "rgba(238, 242, 244, 0.45)";
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(point.x, top);
  ctx.lineTo(point.x, bottom);
  ctx.stroke();
  ctx.fillStyle = "#63b3ff";
  ctx.strokeStyle = "#181c20";
  ctx.lineWidth = 2;
  ctx.beginPath();
  ctx.arc(point.x, point.y, 4, 0, Math.PI * 2);
  ctx.fill();
  ctx.stroke();
}

function positionChartTooltip(point) {
  const tooltip = ids.chartTooltip;
  const row = point.data;
  const pnlClass = cls(row.total_pnl);
  const pnlLabel = row.total_pnl > 0 ? "盈利" : row.total_pnl < 0 ? "亏损" : "持平";
  const liveWalletChart = Boolean(window.ManagedLiveUI?.active(latestStatus));
  tooltip.innerHTML = hasSeparatePaperLedger(accountScope) ? `
    <div class="chart-tooltip-time">${safe(formatChartTime(row.created_at))}</div>
    ${liveWalletChart ? "" : `<div class="chart-tooltip-row"><span>模拟已结算净值</span><strong>${money.format(row.total_equity)}</strong></div>`}
    <div class="chart-tooltip-row"><span>${liveWalletChart ? "实盘" : "模拟"}累计已结算盈亏</span><strong class="${pnlClass}">${signedMoney(row.realized_pnl)}</strong></div>
  ` : liveWalletChart ? `
    <div class="chart-tooltip-time">${safe(formatChartTime(row.created_at))}</div>
    <div class="chart-tooltip-row"><span>钱包总资产</span><strong>${money.format(row.total_equity)}</strong></div>
    <div class="chart-tooltip-row"><span>较区间起点变化</span><strong class="${pnlClass}">${signedMoney(row.total_pnl)}</strong></div>
    <div class="chart-tooltip-row"><span>钱包现金余额</span><strong>${money.format(row.cash_balance)}</strong></div>
  ` : `
    <div class="chart-tooltip-time">${safe(formatChartTime(row.created_at))}</div>
    <div class="chart-tooltip-row"><span>总资产</span><strong>${money.format(row.total_equity)}</strong></div>
    <div class="chart-tooltip-row"><span>总盈亏</span><strong class="${pnlClass}">${signedMoney(row.total_pnl)}</strong></div>
    <div class="chart-tooltip-row"><span>状态</span><strong class="${pnlClass}">${pnlLabel}</strong></div>
    <div class="chart-tooltip-row"><span>可用资金</span><strong>${money.format(row.cash_balance)}</strong></div>
    <div class="chart-tooltip-row"><span>持仓风险</span><strong>${money.format(row.open_risk)}</strong></div>
  `;
  tooltip.hidden = false;
  const canvasRect = ids.chart.getBoundingClientRect();
  const parentRect = tooltip.parentElement.getBoundingClientRect();
  const width = tooltip.offsetWidth;
  const height = tooltip.offsetHeight;
  let left = canvasRect.left - parentRect.left + point.x + 12;
  let top = canvasRect.top - parentRect.top + point.y - height - 10;
  if (left + width > parentRect.width - 6) left = canvasRect.left - parentRect.left + point.x - width - 12;
  top = Math.max(4, Math.min(parentRect.height - height - 4, top));
  tooltip.style.left = `${Math.max(4, left)}px`;
  tooltip.style.top = `${top}px`;
}

function formatChartTime(seconds) {
  return new Date(seconds * 1000).toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

function drawSettlementPath(ctx, points) {
  for (let i = 1; i < points.length; i += 1) {
    ctx.lineTo(points[i].x, points[i - 1].y);
    ctx.lineTo(points[i].x, points[i].y);
  }
}

function drawSmoothChartPath(ctx, points, moveToFirst = true) {
  if (!points.length) return;
  if (moveToFirst) ctx.moveTo(points[0].x, points[0].y);
  if (points.length === 1) return;
  for (let index = 1; index < points.length - 1; index += 1) {
    const current = points[index];
    const next = points[index + 1];
    const midX = (current.x + next.x) / 2;
    const midY = (current.y + next.y) / 2;
    ctx.quadraticCurveTo(current.x, current.y, midX, midY);
  }
  const last = points[points.length - 1];
  ctx.lineTo(last.x, last.y);
}

function statusDeliveryAgeMs() {
  return lastStatusDeliveredAt ? Math.max(0, Date.now() - lastStatusDeliveredAt) : Infinity;
}

function statusServerNowMs() {
  return Date.now() - (statusClockOffsetMs || 0);
}

function syncStatusClock(response, startedAt) {
  const serverAt = Date.parse(response.headers.get("Date"));
  if (!Number.isFinite(serverAt)) return null;
  const receivedAt = Date.now();
  // HTTP Date has second resolution. The server wrote it between the request and response.
  const minOffset = startedAt - serverAt - 999;
  const maxOffset = receivedAt - serverAt;
  const clocksAgree = minOffset <= 0 && maxOffset >= 0;
  statusClockOffsetMs = clocksAgree ? 0 : (minOffset + maxOffset) / 2;
  statusClockUncertaintyMs = clocksAgree ? 999 : (maxOffset - minOffset) / 2;
  return serverAt;
}

function streamIsBacklogged() {
  return statusStream && lastStatusStreamSentAt > 0
    && statusServerNowMs() - lastStatusStreamSentAt > STATUS_BACKLOG_MS + statusClockUncertaintyMs;
}

function noteStatusDelivery(sentAt, precisionMs = 0) {
  const now = Date.now();
  let deliveredAt = now;
  if (Number.isFinite(sentAt) && sentAt > 0) {
    if (sentAt + precisionMs < lastStatusServerAt) return false;
    lastStatusServerAt = Math.max(lastStatusServerAt, sentAt);
    deliveredAt = Math.min(now, sentAt + (statusClockOffsetMs || 0));
  }
  lastStatusDeliveredAt = Math.max(lastStatusDeliveredAt, deliveredAt);
  return true;
}

function acceptStatus(data, refreshAuxiliary) {
  applyStatusPayload(data, { refreshAuxiliary: refreshAuxiliary || statusNeedsAuxiliary });
  statusNeedsAuxiliary = false;
  if (statusReceived) return;
  statusReceived = true;
  if (samplePageActive()) loadSampleCandidates({ renderLoading: true }).catch(showError);
  if (marketPageActive()) {
    loadMarketLlmTerminal(true).catch(showError);
    loadMarketScoutState(true).catch(showError);
  }
  if (!btcRuntimePaused) {
    connectPriceSocket();
    connectOkxSocket();
    connectBinanceMarketSocket();
  }
}

function loadStatus(manual = false) {
  if (manual) return loadManualTickStatus();
  if (statusRequest) return statusRequest.promise;
  const controller = new AbortController();
  const revision = statusStreamRevision;
  const startedAt = Date.now();
  const timeout = setTimeout(() => controller.abort(), STATUS_REQUEST_TIMEOUT_MS);
  const request = { controller };
  statusRequest = request;
  request.promise = (async () => {
    try {
      const res = await fetch("/api/status", { signal: controller.signal });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const serverAt = syncStatusClock(res, startedAt);
      const data = await res.json();
      if (statusRequest !== request || !pageVisible) return;
      if (statusStreamRevision !== revision && !(streamIsBacklogged() && serverAt > lastStatusServerAt + 1000)) return;
      if (!noteStatusDelivery(serverAt, 999)) return;
      acceptStatus(data, true);
    } catch (error) {
      if (statusRequest === request && statusStreamRevision === revision && pageVisible) throw error;
    } finally {
      clearTimeout(timeout);
      if (statusRequest === request) statusRequest = null;
    }
  })();
  return request.promise;
}

async function loadManualTickStatus() {
  const revision = statusStreamRevision;
  const startedAt = Date.now();
  const res = await fetch("/api/tick", { method: "POST" });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const serverAt = syncStatusClock(res, startedAt);
  const data = await res.json();
  if (revision === statusStreamRevision && pageVisible) {
    if (!noteStatusDelivery(serverAt, 999)) return;
    applyStatusPayload(data, { manual: true, refreshAuxiliary: true });
  }
}

async function runManualTick() {
  await loadStatus();
}

function usesSharedMarketInputs(data = latestStatus) {
  return Boolean(data?.runtime?.market_input_alignment?.enabled);
}

function applyStatusPayload(data, options = {}) {
  const manual = Boolean(options.manual);
  const refreshAuxiliary = options.refreshAuxiliary !== false;
  const wasShared = usesSharedMarketInputs();
  latestStatus = data;
  applyBtcRuntimeState(data);
  if (data.runtime.current_market) applyMarket(data.runtime.current_market);
  if (usesSharedMarketInputs(data)) {
    if (marketSocket || priceSocket || okxSocket || binanceMarketSocket) closeBtcSockets();
    activeMarket = data.runtime.current_market || null;
    quotes = { ...(data.runtime.paper_quotes || {}) };
    priceState = { ...(data.runtime.paper_price || {}) };
    marketWsStatus = "shared-live"; priceWsStatus = data.runtime.market_input_alignment.ready ? "shared-live" : "warming";
    okxWsStatus = data.runtime.ws_status?.backend_okx_ws || "waiting";
    binanceMarketWsStatus = data.runtime.ws_status?.backend_binance_ws || "waiting";
    if (priceState.chainlink && priceState.chainlink_updated_ms) recordRealtimePriceEvent("chainlink",priceState.chainlink,priceState.chainlink_updated_ms);
  } else {
    if (data.runtime.latest_quotes && !Object.keys(quotes).length) quotes = data.runtime.latest_quotes;
    if (data.runtime.latest_price && !priceState.chainlink && !priceState.binance) priceState = { ...priceState, ...data.runtime.latest_price };
    if (wasShared && !btcRuntimePaused) { connectMarketSocket(); connectPriceSocket(); connectOkxSocket(); connectBinanceMarketSocket(); }
  }
  if (!isMainScope(recentDataScope)) {
    data.recent_trades = recentRows;
    data.recent_trades_meta = recentMeta;
    data.recent_trades_summary = recentSummary;
  } else if (recentFilterActive()) {
    data.recent_trades = recentRows;
    data.recent_trades_meta = recentMeta;
    data.recent_trades_summary = recentSummary;
  } else {
    applyRecentPage(data.recent_trades, data.recent_trades_meta, data.recent_trades_summary);
  }
  if (!isMainScope(orderDataScope)) {
    data.recent_orders = orderRows;
    data.recent_orders_meta = orderMeta;
  } else if (orderStatusFilter === "all") {
    applyOrderPage(data.recent_orders, data.recent_orders_meta);
  } else {
    data.recent_orders = orderRows;
    data.recent_orders_meta = orderMeta;
  }
  renderAll(data, { forceOrder: manual });
  if (!refreshAuxiliary) return;
  loadEquityCurve(false).catch(showError);
  loadOrders(orderStatusFilter !== "all").catch(showError);
  refreshVisibleScopedRecentTrades().catch(showError);
  if (strategyExperimentViewActive()) {
    loadStrategyExperimentTables({ force: manual }).catch(showError);
  }
}

function applyStatusChange(snapshot, path, value, remove) {
  if (!Array.isArray(path) || !path.length) throw new Error("状态更新路径为空");
  let node = snapshot;
  for (const [index, key] of path.entries()) {
    const validKey = Array.isArray(node)
      ? Number.isSafeInteger(key) && key >= 0 && key < node.length
      : node !== null && typeof node === "object" && typeof key === "string";
    if (!validKey) throw new Error("状态更新路径无效");
    const exists = Object.prototype.hasOwnProperty.call(node, key);
    if (index < path.length - 1) {
      if (!exists) throw new Error("状态更新路径缺失");
      node = node[key];
    } else if (remove) {
      if (!exists || Array.isArray(node)) throw new Error("状态删除路径无效");
      delete node[key];
    } else {
      Object.defineProperty(node, key, { value, configurable: true, enumerable: true, writable: true });
    }
  }
}

function closeStatusStream() {
  if (statusStream) statusStream.close();
  statusStream = null;
  lastStatusStreamSentAt = 0;
}

function handleStatusConnectionError() {
  if (!pageVisible) return;
  if (latestStatus?.runtime) {
    renderRuntime(latestStatus.runtime);
    return;
  }
  ids.runtime.dataset.state = "blocked";
  ids.runtime.textContent = "页面正在重连";
  ids.runtime.classList.add("error");
  ids.lastTick.textContent = "等待服务器返回状态，连接恢复后会自动更新";
}

function connectStatusStream() {
  if (!pageVisible || !window.EventSource || statusStream) return;
  const stream = new EventSource("/api/status-stream?format=delta");
  statusStream = stream;
  lastStatusStreamAt = Date.now();
  let snapshot = null;
  let seq = 0;
  const recover = () => {
    if (stream !== statusStream) return;
    closeStatusStream();
    if (pageVisible) loadStatus().catch(handleStatusConnectionError);
  };
  stream.onerror = recover;
  stream.onmessage = (event) => {
    if (stream !== statusStream || !pageVisible) return;
    let frame;
    try {
      frame = JSON.parse(event.data);
      if (frame.type === "ping") {
        if (!snapshot || frame.seq !== seq) throw new Error("状态心跳序号无效");
      } else {
        if (frame.seq !== seq + 1) throw new Error("状态更新序号不连续");
        if (frame.type === "full" && frame.data?.runtime) {
          snapshot = frame.data;
        } else if (frame.type === "delta" && snapshot && frame.base === seq) {
          if (!Array.isArray(frame.set) || !Array.isArray(frame.remove)) throw new Error("状态更新格式无效");
          for (const update of frame.set) {
            if (!Array.isArray(update) || update.length !== 2) throw new Error("状态更新项无效");
            applyStatusChange(snapshot, update[0], update[1], false);
          }
          for (const path of frame.remove) applyStatusChange(snapshot, path, undefined, true);
        } else {
          throw new Error("缺少完整状态");
        }
        seq = frame.seq;
      }
    } catch {
      recover();
      return;
    }
    lastStatusStreamAt = Date.now();
    lastStatusStreamSentAt = frame.sent_at_ms;
    if (!noteStatusDelivery(frame.sent_at_ms)) return;
    statusStreamRevision += 1;
    // Table filters and renderers keep their own mutable copy of the wire snapshot.
    if (frame.type !== "ping") acceptStatus(structuredClone(snapshot), false);
  };
}

function maintainStatusConnection() {
  if (!pageVisible) return;
  const now = Date.now();
  const silence = now - lastStatusStreamAt;
  const wasStalled = statusStream && silence >= STATUS_STREAM_STALE_MS;
  const backlogged = streamIsBacklogged();
  if (backlogged && statusClockOffsetMs !== null && now - lastStatusBacklogRestartAt >= STATUS_BACKLOG_MS) {
    lastStatusBacklogRestartAt = now;
    closeStatusStream();
  } else if (silence >= STATUS_STREAM_TIMEOUT_MS) {
    closeStatusStream();
  }
  connectStatusStream();
  if (!statusStream || wasStalled || backlogged) loadStatus().catch(handleStatusConnectionError);
}

async function loadEquityCurve(force = false) {
  if (window.ManagedLiveUI?.active(latestStatus) || isFirstStrongScope(accountScope)) return;
  const now = Date.now();
  if (equityCurveInFlight) {
    if (force) equityCurvePendingForce = true;
    return;
  }
  if (!force && now - lastEquityCurveFetchMs < EQUITY_CURVE_REFRESH_MS) return;
  equityCurveInFlight = true;
  const requestScope = accountScope;
  const selection = parseAccountScope(requestScope);
  try {
    const params = new URLSearchParams({
      days: String(EQUITY_CURVE_DAYS),
      max_points: String(EQUITY_CURVE_MAX_POINTS),
    });
    if (selection.scope === "experiment") {
      params.set("account_scope", "strategy_experiment");
      params.set("variant_id", selection.variantId);
      if (isExitSettleScope(requestScope)) params.set("full_history", "1");
    } else if (selection.scope === "live") {
      params.set("account_scope", "live");
      params.set("variant_id", selection.variantId);
    } else if (selection.scope === "live_paper") {
      params.set("account_scope", "live_paper");
      params.set("variant_id", selection.variantId);
    } else {
      params.set("account_scope", "main");
    }
    const res = await fetch(`/api/equity-curve?${params.toString()}`);
    if (!res.ok) throw new Error(`equity curve HTTP ${res.status}`);
    const payload = await res.json();
    if (requestScope !== accountScope || window.ManagedLiveUI?.active(latestStatus)) return;
    const rows = Array.isArray(payload.equity_curve) ? payload.equity_curve : [];
    equityCurveRows = rows;
    equityCurveMeta = payload.equity_curve_meta || {};
    lastEquityCurveFetchMs = Date.now();
    renderAll(latestStatus, { forceChart: true });
  } finally {
    equityCurveInFlight = false;
    if (equityCurvePendingForce) {
      equityCurvePendingForce = false;
      loadEquityCurve(true).catch(showError);
    }
  }
}

function applyRecentPage(rows = [], meta = {}, summary = {}, options = {}) {
  const incoming = Array.isArray(rows) ? rows : [];
  if (options.replace) {
    recentRows = incoming;
  } else if (recentRows.length > incoming.length) {
    const seen = new Set(incoming.map((row) => row.id));
    recentRows = incoming.concat(recentRows.filter((row) => !seen.has(row.id)));
  } else {
    recentRows = incoming;
  }
  const total = Number(meta.total || recentRows.length || 0);
  recentMeta = {
    limit: Number(meta.limit || RECENT_PAGE_SIZE),
    offset: 0,
    loaded: recentRows.length,
    total,
    has_more: Boolean(meta.has_more || recentRows.length < total),
    start_at: meta.start_at ?? recentFilters.start_at,
    end_at: meta.end_at ?? recentFilters.end_at,
  };
  recentSummary = summary || recentSummary || {};
  recentLoading = false;
  if (latestStatus) {
    latestStatus.recent_trades = recentRows;
    latestStatus.recent_trades_meta = recentMeta;
    latestStatus.recent_trades_summary = recentSummary;
  }
}

function applyOrderPage(rows = [], meta = {}, options = {}) {
  const incoming = Array.isArray(rows) ? rows : [];
  const incomingFilter = String(meta.status_filter || orderStatusFilter || "all");
  const replaceRows = Boolean(options.replace) || incomingFilter !== orderMeta.status_filter;
  if (replaceRows) {
    orderRows = incoming;
  } else if (orderRows.length > incoming.length) {
    const seen = new Set(incoming.map((row) => row.id));
    orderRows = incoming.concat(orderRows.filter((row) => !seen.has(row.id)));
  } else {
    orderRows = incoming;
  }
  const total = Number(meta.total || orderRows.length || 0);
  orderMeta = {
    limit: Number(meta.limit || ORDER_PAGE_SIZE),
    offset: 0,
    loaded: orderRows.length,
    total,
    has_more: Boolean(meta.has_more || orderRows.length < total),
    status_filter: incomingFilter,
  };
  if (latestStatus) {
    latestStatus.recent_orders = orderRows;
    latestStatus.recent_orders_meta = orderMeta;
  }
}

function strategyExperimentViewActive() {
  return [openDataScope, orderDataScope, recentDataScope].some((scope) => (
    !hasSeparatePaperLedger(scope) && (isExperimentAggregateScope(scope) || isExperimentVariantScope(scope))
  ));
}

async function loadStrategyExperimentTables(options = {}) {
  if (strategyTablesLoading) return;
  const force = Boolean(options.force);
  const now = Date.now();
  if (!force && strategyTables && now - lastStrategyTablesFetchMs < 5_000) return;
  strategyTablesLoading = true;
  try {
    const params = new URLSearchParams({
      trade_limit: String(options.tradeLimit || strategyTradeLimit),
      order_limit: String(options.orderLimit || strategyOrderLimit),
      status: orderStatusFilter,
    });
    if (recentFilters.start_at !== null) params.set("start_at", String(recentFilters.start_at));
    if (recentFilters.end_at !== null) params.set("end_at", String(recentFilters.end_at));
    const res = await fetch(`/api/strategy-experiments-tables?${params.toString()}`);
    if (!res.ok) throw new Error(`strategy experiment tables HTTP ${res.status}`);
    strategyTables = await res.json();
    lastStrategyTablesFetchMs = Date.now();
    strategyOrderLimit = Number(strategyTables?.recent_orders_meta?.limit || strategyOrderLimit);
    strategyTradeLimit = Number(strategyTables?.recent_trades_meta?.limit || strategyTradeLimit);
    if (recentDataScope === "experiment") recentLoading = false;
  } finally {
    strategyTablesLoading = false;
  }
  renderAll(latestStatus, { force: true, forceOrder: true });
}

async function loadOrders(force = false) {
  if (isFirstStrongScope(orderDataScope)) {
    const rows = window.FirstStrongPaper.orderPage(orderStatusFilter);
    orderRows = rows;
    orderMeta = {total:rows.length, loaded:rows.length, has_more:false, status_filter:orderStatusFilter};
    renderRecentOrders(rows, {force});
    return;
  }
  if (isExperimentAggregateScope(orderDataScope)) {
    await loadStrategyExperimentTables({ force, orderLimit: strategyOrderLimit });
    return;
  }
  if (!force && isMainScope(orderDataScope) && orderRows.length && orderMeta.status_filter === orderStatusFilter) return;
  const requestScope = orderDataScope;
  const requestStatusFilter = orderStatusFilter;
  const params = new URLSearchParams({ limit: String(ORDER_PAGE_SIZE), offset: "0", status: orderStatusFilter });
  appendScopeParams(params, requestScope);
  const res = await fetch(`/api/orders?${params.toString()}`);
  if (!res.ok) throw new Error(`orders HTTP ${res.status}`);
  const page = await res.json();
  if (requestScope !== orderDataScope || requestStatusFilter !== orderStatusFilter) return;
  applyOrderPage(page.recent_orders, page.recent_orders_meta || { status_filter: orderStatusFilter }, { replace: force });
  renderRecentOrders(orderRows, { force });
}

async function loadMoreOrders() {
  if (isExperimentAggregateScope(orderDataScope)) {
    const loaded = Number(strategyTables?.recent_orders_meta?.loaded || strategyTables?.recent_orders?.length || 0);
    strategyOrderLimit = Math.min(200, loaded + ORDER_PAGE_SIZE);
    await loadStrategyExperimentTables({ force: true, orderLimit: strategyOrderLimit });
    return;
  }
  if (!orderMeta.has_more) return;
  const params = new URLSearchParams({
    limit: String(ORDER_PAGE_SIZE),
    offset: String(orderRows.length),
    status: orderStatusFilter,
  });
  appendScopeParams(params, orderDataScope);
  const res = await fetch(`/api/orders?${params.toString()}`);
  if (!res.ok) throw new Error(`orders HTTP ${res.status}`);
  const page = await res.json();
  const nextRows = Array.isArray(page.recent_orders) ? page.recent_orders : [];
  const seen = new Set(orderRows.map((row) => row.id));
  orderRows = orderRows.concat(nextRows.filter((row) => !seen.has(row.id)));
  const meta = page.recent_orders_meta || {};
  orderMeta = {
    limit: Number(meta.limit || ORDER_PAGE_SIZE),
    offset: 0,
    loaded: orderRows.length,
    total: Number(meta.total || orderRows.length),
    has_more: orderRows.length < Number(meta.total || orderRows.length),
    status_filter: String(meta.status_filter || orderStatusFilter),
  };
  if (latestStatus) {
    latestStatus.recent_orders = orderRows;
    latestStatus.recent_orders_meta = orderMeta;
  }
  renderRecentOrders(orderRows, { force: true });
}

async function toggleOrderFills(orderId) {
  if (!orderId) return;
  if (expandedOrderId === orderId) {
    expandedOrderId = null;
    renderRecentOrders(orderRows, { force: true });
    return;
  }
  expandedOrderId = orderId;
  const scope = orderDataScope;
  const cacheKey = scope + ":" + orderId;
  if (!orderFillCache.has(cacheKey)) {
    loadingOrderId = orderId;
    renderRecentOrders(orderRows, { force: true });
    try {
      const params = new URLSearchParams({ order_id: String(orderId) });
      appendScopeParams(params, scope);
      const res = await fetch(`/api/order-fills?${params.toString()}`);
      if (!res.ok) throw new Error(`order fills HTTP ${res.status}`);
      const payload = await res.json();
      orderFillCache.set(cacheKey, Array.isArray(payload.fills) ? payload.fills : []);
    } finally {
      if (orderDataScope === scope && loadingOrderId === orderId) loadingOrderId = null;
    }
  }
  renderRecentOrders(orderRows, { force: true });
}

async function toggleExperimentDetail(variantId) {
  if (!variantId) return;
  if (expandedExperimentId === variantId) {
    expandedExperimentId = null;
    lastExperimentRenderKey = "";
    renderStrategyExperiments(latestStatus?.runtime || {});
    return;
  }
  expandedExperimentId = variantId;
  loadingExperimentId = variantId;
  lastExperimentRenderKey = "";
  renderStrategyExperiments(latestStatus?.runtime || {});
  try {
    const params = new URLSearchParams({
      variant_id: variantId,
      trade_limit: "6",
      order_limit: "6",
    });
    const res = await fetch(`/api/strategy-experiments?${params.toString()}`);
    if (!res.ok) throw new Error(`strategy experiment HTTP ${res.status}`);
    experimentDetailCache.set(variantId, await res.json());
  } finally {
    loadingExperimentId = null;
  }
  lastExperimentRenderKey = "";
  renderStrategyExperiments(latestStatus?.runtime || {});
}

async function cancelOrder(orderId) {
  if (!orderId) return;
  const res = await fetch("/api/cancel-order", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ order_id: orderId }),
  });
  if (!res.ok) throw new Error(`cancel order HTTP ${res.status}`);
  const payload = await res.json();
  if (payload.not_canceled && Object.keys(payload.not_canceled).length) {
    const reason = payload.not_canceled[String(orderId)] || "取消失败";
    throw new Error(reason);
  }
  await loadStatus();
  await loadOrders(true);
  renderRecentOrders(orderRows, { force: true });
}

async function cancelOrders(scope) {
  const res = await fetch("/api/cancel-orders", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ scope }),
  });
  if (!res.ok) throw new Error(`cancel orders HTTP ${res.status}`);
  const payload = await res.json();
  if (!(payload.canceled || []).length && payload.not_canceled && Object.keys(payload.not_canceled).length) {
    throw new Error(Object.values(payload.not_canceled)[0] || "批量取消失败");
  }
  await loadStatus();
  await loadOrders(true);
  renderRecentOrders(orderRows, { force: true });
}

async function sellLiveTrade(tradeId) {
  if (!tradeId) return;
  const res = await fetch("/api/live-sell", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ trade_id: tradeId }),
  });
  if (!res.ok) throw new Error(`live sell HTTP ${res.status}`);
  await loadStatus();
  if (isLiveScope(openDataScope) || isLiveScope(orderDataScope) || isLiveScope(recentDataScope)) {
    await loadOrders(true);
    await loadRecentTradesPage(true);
  }
}

function confirmLiveSell(tradeId) {
  return window.confirm(`确认实盘卖出持仓 ${tradeId}？`);
}

function handleOrderStatusFilterChange() {
  orderStatusFilter = ids.orderStatusFilter.value || "all";
  orderPage = 1;
  expandedOrderId = null;
  loadingOrderId = null;
  orderRows = [];
  orderMeta = { limit: ORDER_PAGE_SIZE, offset: 0, loaded: 0, total: 0, has_more: false, status_filter: orderStatusFilter };
  if (latestStatus) {
    latestStatus.recent_orders = orderRows;
    latestStatus.recent_orders_meta = orderMeta;
  }
  renderRecentOrders(orderRows, { force: true });
  if (isExperimentAggregateScope(orderDataScope)) {
    strategyOrderLimit = ORDER_PAGE_SIZE;
    loadStrategyExperimentTables({ force: true, orderLimit: strategyOrderLimit }).catch(showError);
  } else {
    loadOrders(true).catch(showError);
  }
}

function handleDataScopeChange(kind, value) {
  const normalized = value || "main";
  if (kind === "open") {
    openDataScope = normalized;
    pendingOpenRender = false;
    lastOpenRenderKey = "";
  }
  if (kind === "order") {
    orderDataScope = normalized;
    orderPage = 1;
    expandedOrderId = null;
    loadingOrderId = null;
    orderRows = [];
    orderMeta = { limit: ORDER_PAGE_SIZE, offset: 0, loaded: 0, total: 0, has_more: false, status_filter: orderStatusFilter };
    if (latestStatus) {
      latestStatus.recent_orders = orderRows;
      latestStatus.recent_orders_meta = orderMeta;
    }
    lastOrderRenderKey = "";
  }
  if (kind === "recent") {
    recentDataScope = normalized;
    recentPage = 1;
    lastRecentRenderKey = "";
    recentRows = [];
    recentSummary = null;
    recentMeta = {
      limit: RECENT_PAGE_SIZE,
      offset: 0,
      loaded: 0,
      total: 0,
      has_more: false,
      start_at: recentFilters.start_at,
      end_at: recentFilters.end_at,
    };
    if (isExperimentAggregateScope(normalized)) recentLoading = false;
    else recentLoading = true;
  }
  renderAll(latestStatus, { force: true, forceOrder: true });
  if (!hasSeparatePaperLedger(normalized) && (isExperimentAggregateScope(normalized) || isExperimentVariantScope(normalized))) {
    if (kind === "order") strategyOrderLimit = ORDER_PAGE_SIZE;
    if (kind === "recent") strategyTradeLimit = RECENT_PAGE_SIZE;
    loadStrategyExperimentTables({ force: true }).catch(showError);
  }
  if (kind === "order") {
    loadOrders(true).catch(showError);
  } else if (kind === "recent" && !recentRows.length) {
    loadRecentTradesPage(true).catch(showError);
  }
}

function confirmCancelOrders(scope) {
  const label = scope === "all" ? "取消全部 Paper 活跃挂单" : "取消当前市场 Paper 活跃挂单";
  return window.confirm(`确认${label}？`);
}

function bindCancelOrdersButton(button, scope) {
  button.addEventListener("click", () => {
    if (!confirmCancelOrders(scope)) return;
    button.disabled = true;
    cancelOrders(scope).catch((error) => {
      button.disabled = false;
      showError(error);
    });
  });
}

function recentFilterActive() {
  return recentFilters.start_at !== null || recentFilters.end_at !== null;
}

function recentFilterKey() {
  return `${recentFilters.start_at ?? ""}:${recentFilters.end_at ?? ""}`;
}

function datetimeLocalToSeconds(value) {
  if (!value) return null;
  const millis = new Date(value).getTime();
  if (!Number.isFinite(millis)) throw new Error("时间格式不正确");
  return Math.floor(millis / 1000);
}

function recentTradeQueryParams(offset, scope = recentDataScope) {
  const params = new URLSearchParams({
    limit: String(RECENT_PAGE_SIZE),
    offset: String(offset),
  });
  if (recentFilters.start_at !== null) params.set("start_at", String(recentFilters.start_at));
  if (recentFilters.end_at !== null) params.set("end_at", String(recentFilters.end_at));
  appendScopeParams(params, scope);
  return params;
}

async function loadRecentTradesPage(replace = false, options = {}) {
  if (isFirstStrongScope(recentDataScope)) {
    const page = window.FirstStrongPaper.tradePage(recentFilters);
    recentRows = page.rows;
    recentMeta = {total:recentRows.length, loaded:recentRows.length, has_more:false, ...recentFilters};
    recentSummary = page.summary;
    recentLoading = false;
    renderRecentTrades(recentRows);
    return;
  }
  const requestScope = recentDataScope;
  const requestFilterKey = recentFilterKey();
  if (isExperimentAggregateScope(requestScope)) {
    strategyTradeLimit = replace ? RECENT_PAGE_SIZE : Math.min(500, Number(strategyTables?.recent_trades_meta?.loaded || 0) + RECENT_PAGE_SIZE);
    await loadStrategyExperimentTables({ force: true, tradeLimit: strategyTradeLimit });
    return;
  }
  const offset = replace ? 0 : recentRows.length;
  const params = recentTradeQueryParams(offset, requestScope);
  const res = await fetch(`/api/recent-trades?${params.toString()}`);
  if (!res.ok) throw new Error(`recent trades HTTP ${res.status}`);
  const page = await res.json();
  if (requestScope !== recentDataScope || requestFilterKey !== recentFilterKey()) return;
  const nextRows = Array.isArray(page.recent_trades) ? page.recent_trades : [];
  const meta = page.recent_trades_meta || {};
  if (replace) {
    applyRecentPage(nextRows, meta, page.recent_trades_summary, { replace: true });
  } else {
    const seen = new Set(recentRows.map((row) => row.id));
    recentRows = recentRows.concat(nextRows.filter((row) => !seen.has(row.id)));
    recentMeta = {
      limit: Number(meta.limit || RECENT_PAGE_SIZE),
      offset: 0,
      loaded: recentRows.length,
      total: Number(meta.total || recentRows.length),
      has_more: recentRows.length < Number(meta.total || recentRows.length),
      start_at: meta.start_at ?? recentFilters.start_at,
      end_at: meta.end_at ?? recentFilters.end_at,
    };
    recentSummary = page.recent_trades_summary || recentSummary || {};
    if (latestStatus) {
      latestStatus.recent_trades = recentRows;
      latestStatus.recent_trades_meta = recentMeta;
      latestStatus.recent_trades_summary = recentSummary;
    }
  }
  if (options.forceRender !== false) lastRecentRenderKey = "";
  renderRecentTrades(recentRows);
}

function recentScopeNeedsDirectRefresh(scope = recentDataScope) {
  return isLiveScope(scope) || isLivePaperScope(scope) || isExperimentVariantScope(scope);
}

async function refreshVisibleScopedRecentTrades() {
  if (!recentScopeNeedsDirectRefresh(recentDataScope) || scopedRecentRefreshInFlight) return;
  scopedRecentRefreshInFlight = true;
  try {
    await loadRecentTradesPage(true, { forceRender: false });
  } finally {
    scopedRecentRefreshInFlight = false;
  }
}

async function applyRecentTradeFilter() {
  const startAt = datetimeLocalToSeconds(ids.recentStartTime.value);
  const endAt = datetimeLocalToSeconds(ids.recentEndTime.value);
  if (startAt !== null && endAt !== null && endAt < startAt) {
    throw new Error("结束时间不能早于开始时间");
  }
  recentFilters = { start_at: startAt, end_at: endAt };
  recentPage = 1;
  recentRows = [];
  recentSummary = null;
  recentMeta = { limit: RECENT_PAGE_SIZE, offset: 0, loaded: 0, total: 0, has_more: false, start_at: startAt, end_at: endAt };
  setRecentLoading(true);
  ids.applyRecentFilter.disabled = true;
  ids.resetRecentFilter.disabled = true;
  try {
    await loadRecentTradesPage(true);
  } finally {
    ids.applyRecentFilter.disabled = false;
    ids.resetRecentFilter.disabled = false;
  }
}

async function resetRecentTradeFilter() {
  ids.recentStartTime.value = "";
  ids.recentEndTime.value = "";
  recentFilters = { start_at: null, end_at: null };
  recentPage = 1;
  recentRows = [];
  recentSummary = null;
  recentMeta = { limit: RECENT_PAGE_SIZE, offset: 0, loaded: 0, total: 0, has_more: false, start_at: null, end_at: null };
  setRecentLoading(true);
  await loadRecentTradesPage(true);
}

async function togglePaperPause() {
  const paused = !Boolean(latestStatus?.runtime?.paper_trading?.paused);
  return withButtonLoading(ids.paperPauseToggle, async () => {
    const res = await fetch("/api/paper-pause", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ paused }),
    });
    if (!res.ok) throw new Error(`paper pause HTTP ${res.status}`);
    const payload = await res.json();
    latestStatus = payload.snapshot || latestStatus;
    expandedOrderId = null;
    loadingOrderId = null;
    orderPage = 1;
    recentPage = 1;
    orderRows = [];
    recentRows = [];
    lastOrderRenderKey = "";
    lastRecentRenderKey = "";
    renderAll(latestStatus, { force: true, forceChart: true, forceOrder: true });
    loadOrders(true).catch(showError);
    loadRecentTradesPage(true).catch(showError);
  });
}

function liveSettingsPayload(overrides = {}) {
  return {
    enabled: ids.liveEnabled?.checked || false,
    live_strategy_id: normalizeLiveRealStrategyId(ids.liveStrategyId?.value || LIVE_REAL_DEFAULT_STRATEGY_ID),
    initial_balance: toNumber(ids.liveInitialBalance?.value) ?? 20,
    stake_dollars: toNumber(ids.liveStakeDollars?.value) ?? 2,
    max_open_trades: Math.max(1, Math.round(toNumber(ids.liveMaxOpenTrades?.value) ?? 2)),
    max_entry_price: Math.max(0.01, Math.min(0.99, toNumber(ids.liveMaxEntryPrice?.value) ?? 0.72)),
    max_daily_loss: toNumber(ids.liveMaxDailyLoss?.value) ?? 6,
    max_total_drawdown: toNumber(ids.liveMaxTotalDrawdown?.value) ?? 12,
    retry_count: Math.max(0, Math.round(toNumber(ids.liveRetryCount?.value) ?? 2)),
    retry_delay_ms: Math.max(0, Math.round(toNumber(ids.liveRetryDelayMs?.value) ?? 250)),
    paper_stop_win_take_profit_pct: Math.max(0, Math.min(100, toNumber(ids.livePaperStopWinTakeProfitPct?.value) ?? 8)),
    fallback_sources: (ids.liveFallbackSources || [])
      .filter((input) => input.checked)
      .map((input) => String(input.dataset.liveFallbackSource || "").toLowerCase())
      .filter(Boolean),
    compliance_acknowledged: ids.liveComplianceAck?.checked || false,
    ...overrides,
  };
}

async function saveLiveSettings(overrides = {}) {
  return withButtonLoading(ids.liveSaveSettings, async () => {
    appendLiveLog({ level: "info", title: "保存实盘配置", message: "请求已发送，等待返回" });
    try {
      const res = await fetch("/api/live-settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(liveSettingsPayload(overrides)),
      });
      const payload = await res.json().catch(() => ({ error: `live settings HTTP ${res.status}` }));
      if (!res.ok) throw new Error(payload.error || `live settings HTTP ${res.status}`);
      latestStatus = payload.snapshot || latestStatus;
      clearLiveSettingsDirty();
      if (!Object.keys(overrides || {}).length) setLiveSettingsOpen(false);
      appendLiveLog({ level: "pass", title: "保存实盘配置", message: "已保存" });
      renderAll(latestStatus, { force: true, forceChart: true, forceOrder: true });
    } catch (error) {
      appendLiveLog({ level: "error", title: "保存实盘配置", message: error.message || String(error) });
      throw error;
    }
  });
}

async function saveLiveStrategySelection() {
  const strategyId = normalizeLiveRealStrategyId(ids.liveStrategyId?.value || LIVE_REAL_DEFAULT_STRATEGY_ID);
  return withButtonLoading(ids.liveStrategyId, async () => {
    appendLiveLog({ level: "info", title: "切换实盘策略", message: strategyId });
    try {
      const res = await fetch("/api/live-settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ live_strategy_id: strategyId }),
      });
      const payload = await res.json().catch(() => ({ error: `live strategy HTTP ${res.status}` }));
      if (!res.ok) throw new Error(payload.error || `live strategy HTTP ${res.status}`);
      latestStatus = payload.snapshot || latestStatus;
      clearLiveSettingsDirty([liveSettingsFieldKey(ids.liveStrategyId)]);
      appendLiveLog({ level: "pass", title: "切换实盘策略", message: strategyId });
      renderAll(latestStatus, { force: true, forceChart: true, forceOrder: true });
    } catch (error) {
      appendLiveLog({ level: "error", title: "切换实盘策略", message: error.message || String(error) });
      clearLiveSettingsDirty([liveSettingsFieldKey(ids.liveStrategyId)]);
      renderLivePanel(latestStatus);
      throw error;
    }
  }, () => updateLiveStrategyUi(latestStatus?.settings?.live_trading || {}, latestStatus?.runtime?.live_trading || {}));
}

async function toggleLiveEnabled(enabled) {
  const res = await fetch("/api/live-toggle", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  });
  if (!res.ok) throw new Error(`live toggle HTTP ${res.status}`);
  const payload = await res.json();
  latestStatus = payload.snapshot || latestStatus;
  renderAll(latestStatus, { force: true, forceChart: true, forceOrder: true });
}

async function runLivePreflight() {
  return withButtonLoading(ids.livePreflight, async () => {
    appendLiveLog({ level: "info", title: "预检", message: "请求已发送，等待返回" });
    try {
      const res = await fetch("/api/live-preflight", { method: "POST" });
      if (!res.ok) throw new Error(`live preflight HTTP ${res.status}`);
      const payload = await res.json();
      livePreflight = payload.live_preflight || null;
      latestStatus = payload.snapshot || latestStatus;
      renderAll(latestStatus, { force: true, forceChart: true, forceOrder: true });
    } catch (error) {
      appendLiveLog({ level: "error", title: "预检", message: error.message || String(error) });
      throw error;
    }
  });
}

async function reloadLiveCredentials() {
  return withButtonLoading(ids.liveReloadCredentials, async () => {
    appendLiveLog({ level: "info", title: "重载凭证", message: "请求已发送，等待返回" });
    try {
      const res = await fetch("/api/live-reload-credentials", { method: "POST" });
      if (!res.ok) throw new Error(`live reload credentials HTTP ${res.status}`);
      const payload = await res.json();
      latestStatus = payload.snapshot || latestStatus;
      livePreflight = null;
      liveDoctor = null;
      appendLiveLog({ level: "pass", title: "重载凭证", message: "已刷新本进程凭证缓存" });
      renderAll(latestStatus, { force: true, forceChart: false, forceOrder: false });
    } catch (error) {
      appendLiveLog({ level: "error", title: "重载凭证", message: error.message || String(error) });
      throw error;
    }
  });
}

async function runLiveDoctor() {
  return withButtonLoading(ids.liveDoctor, async () => {
    appendLiveLog({ level: "info", title: "首单检查", message: "请求已发送，等待返回" });
    try {
      const res = await fetch("/api/live-doctor?refresh=true");
      if (!res.ok) throw new Error(`live doctor HTTP ${res.status}`);
      const payload = await res.json();
      liveDoctor = payload.live_doctor || null;
      if (payload.snapshot) latestStatus = payload.snapshot;
      renderAll(latestStatus, { force: true, forceChart: false, forceOrder: false });
    } catch (error) {
      appendLiveLog({ level: "error", title: "首单检查", message: error.message || String(error) });
      throw error;
    }
  });
}

async function fetchLiveDoctor(refresh = true) {
  const res = await fetch(`/api/live-doctor?refresh=${refresh ? "true" : "false"}`);
  if (!res.ok) throw new Error(`live doctor HTTP ${res.status}`);
  const payload = await res.json();
  liveDoctor = payload.live_doctor || null;
  if (payload.snapshot) latestStatus = payload.snapshot;
  return liveDoctor;
}

function liveOnceBodyFromDoctor(doctor) {
  const firstOrder = doctor?.first_order || {};
  const api = firstOrder.recommended_api || {};
  const body = { ...(api.body || {}) };
  body.confirm = "PLACE_REAL_ORDER";
  body.acknowledge_compliance = true;
  body.disable_after = body.disable_after !== false;
  body.wait_ready_seconds = toNumber(body.wait_ready_seconds) ?? 180;
  body.ready_poll_seconds = toNumber(body.ready_poll_seconds) ?? 2;
  body.reconcile_wait_seconds = toNumber(body.reconcile_wait_seconds) ?? 20;
  body.include_evidence = body.include_evidence !== false;
  body.max_stake_dollars = toNumber(body.max_stake_dollars ?? firstOrder.max_stake_dollars) ?? 2;
  return body;
}

async function runLiveOnce() {
  return withButtonLoading(ids.liveOnce, async () => {
    liveOnce = { local_status: "RUNNING", message: "刷新首单检查中" };
    renderLiveOnceResult();
    try {
      const doctor = await fetchLiveDoctor(true);
      renderAll(latestStatus, { force: true, forceChart: false, forceOrder: false });
      const fatal = Array.isArray(doctor?.fatal_one_shot_blockers) ? doctor.fatal_one_shot_blockers : [];
      const canRun = Boolean(doctor && (doctor.ready_for_one_shot_now || doctor.can_wait_for_one_shot));
      if (!canRun || fatal.length) {
        liveOnce = {
          local_status: "BLOCKED",
          blocked: true,
          message: "首单检查未通过，未调用 /api/live-once",
          fatal_blocked_keys: fatal,
          blocked_keys: Array.isArray(doctor?.one_shot_blockers) ? doctor.one_shot_blockers : [],
          checked_at: doctor?.checked_at,
        };
        renderLiveOnceResult();
        return;
      }
      const body = liveOnceBodyFromDoctor(doctor);
      const typed = prompt(`输入 PLACE_REAL_ORDER 执行 one-shot 首单，max stake ${fmtNumberCell(body.max_stake_dollars, 2)} USDC`);
      if (typed !== "PLACE_REAL_ORDER") {
        liveOnce = {
          local_status: "ABORTED",
          message: "确认短语不匹配，未提交真实订单请求",
          checked_at: Date.now() / 1000,
        };
        renderLiveOnceResult();
        return;
      }
      liveOnce = { local_status: "RUNNING", message: "已发送 one-shot 请求，等待官方返回" };
      renderLiveOnceResult();
      const res = await fetch("/api/live-once", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const payload = await res.json().catch(() => ({ error: `live once HTTP ${res.status}` }));
      if (payload.snapshot) latestStatus = payload.snapshot;
      liveOnce = payload.live_once || {
        local_status: res.ok ? "DONE" : "BLOCKED",
        blocked: !res.ok,
        error: payload.error || `live once HTTP ${res.status}`,
      };
      if (liveOnce.preflight) livePreflight = liveOnce.preflight;
      renderAll(latestStatus, { force: true, forceChart: true, forceOrder: true });
      if (!res.ok && !payload.live_once) throw new Error(payload.error || `live once HTTP ${res.status}`);
    } catch (error) {
      appendLiveLog({ level: "error", title: "one-shot 首单", message: error.message || String(error) });
      throw error;
    } finally {
      updateLiveOnceButtonState();
    }
  }, updateLiveOnceButtonState);
}

async function liveEmergencyStop() {
  if (!confirm("确认关闭实盘并请求取消官方 CLOB 全部挂单？")) return;
  return withButtonLoading(ids.liveEmergencyStop, async () => {
    appendLiveLog({ level: "warn", title: "实盘急停", message: "请求已发送，等待取消挂单结果" });
    try {
      const res = await fetch("/api/live-emergency-stop", { method: "POST" });
      if (!res.ok) throw new Error(`live emergency stop HTTP ${res.status}`);
      const payload = await res.json();
      latestStatus = payload.snapshot || latestStatus;
      livePreflight = null;
      renderAll(latestStatus, { force: true, forceChart: true, forceOrder: true });
      const errors = payload.cancel_all?.errors || [];
      if (errors.length) throw new Error(errors[0]);
      appendLiveLog({ level: "pass", title: "实盘急停", message: "实盘已关闭，取消挂单请求已完成" });
    } catch (error) {
      appendLiveLog({ level: "error", title: "实盘急停", message: error.message || String(error) });
      throw error;
    }
  });
}

async function refreshLiveOpenOrders() {
  return withButtonLoading(ids.liveOpenOrdersRefresh, async () => {
    appendLiveLog({ level: "info", title: "刷新挂单", message: "请求已发送，等待官方 open orders 返回" });
    try {
      const res = await fetch("/api/live-open-orders");
      if (!res.ok) throw new Error(`live open orders HTTP ${res.status}`);
      const payload = await res.json();
      latestStatus = payload.snapshot || latestStatus;
      renderAll(latestStatus, { force: true, forceChart: true, forceOrder: true });
      const openOrders = payload.live_open_orders?.open_orders || {};
      const errors = openOrders.errors || [];
      if (errors.length && !openOrders.skipped) throw new Error(errors[0]);
      appendLiveLog({
        level: openOrders.skipped ? "warn" : "pass",
        title: "刷新挂单",
        message: openOrders.skipped ? "凭证未就绪，已跳过官方挂单读取" : `官方 open orders: ${fmtNumberCell(openOrders.count, 0)}`,
      });
    } catch (error) {
      appendLiveLog({ level: "error", title: "刷新挂单", message: error.message || String(error) });
      throw error;
    }
  });
}

async function loadMoreRecentTrades() {
  const meta = isExperimentAggregateScope(recentDataScope) ? strategyTables?.recent_trades_meta || {} : recentMeta;
  const hasMore = Boolean(meta.has_more);
  if (!hasMore) return;
  await loadRecentTradesPage(false);
}

async function ensureOrderRowsForPage(targetPage) {
  const required = Math.max(1, targetPage) * TABLE_PAGE_SIZE;
  let loadedRows = currentOrderRows();
  let meta = isExperimentAggregateScope(orderDataScope) ? strategyTables?.recent_orders_meta || {} : orderMeta;
  let guard = 0;
  while (required > loadedRows.length && Boolean(meta.has_more) && guard < 50) {
    await loadMoreOrders();
    loadedRows = currentOrderRows();
    meta = isExperimentAggregateScope(orderDataScope) ? strategyTables?.recent_orders_meta || {} : orderMeta;
    guard += 1;
  }
}

async function ensureRecentRowsForPage(targetPage) {
  const required = Math.max(1, targetPage) * TABLE_PAGE_SIZE;
  let loadedRows = isExperimentAggregateScope(recentDataScope) ? strategyTables?.recent_trades || [] : recentRows;
  let meta = isExperimentAggregateScope(recentDataScope) ? strategyTables?.recent_trades_meta || {} : recentMeta;
  let guard = 0;
  while (required > loadedRows.length && Boolean(meta.has_more) && guard < 50) {
    await loadMoreRecentTrades();
    loadedRows = isExperimentAggregateScope(recentDataScope) ? strategyTables?.recent_trades || [] : recentRows;
    meta = isExperimentAggregateScope(recentDataScope) ? strategyTables?.recent_trades_meta || {} : recentMeta;
    guard += 1;
  }
}

async function changeOrderPage(step) {
  if (orderPageLoading) return;
  const rows = currentOrderRows();
  const meta = isExperimentAggregateScope(orderDataScope) ? strategyTables?.recent_orders_meta || {} : orderMeta;
  const total = Number(meta.total || rows.length || 0);
  const pageMeta = paginateMeta(total, orderPage);
  const current = pageMeta.currentPage;
  const target = current + step;
  if (pageMeta.totalPages > 0 && target > pageMeta.totalPages) return;
  if (target < 1) return;
  orderPageLoading = true;
  ids.orderPrevPage.disabled = true;
  ids.orderNextPage.disabled = true;
  try {
    await ensureOrderRowsForPage(target);
    orderPage = target;
    lastOrderRenderKey = "";
    renderRecentOrders(currentOrderRows(), { force: true });
  } finally {
    orderPageLoading = false;
  }
}

async function changeRecentPage(step) {
  if (recentPageLoading) return;
  const rows = isExperimentAggregateScope(recentDataScope) ? strategyTables?.recent_trades || [] : recentRows;
  const meta = isExperimentAggregateScope(recentDataScope) ? strategyTables?.recent_trades_meta || {} : recentMeta;
  const total = Number(meta.total || rows.length || 0);
  const pageMeta = paginateMeta(total, recentPage);
  const current = pageMeta.currentPage;
  const target = current + step;
  if (pageMeta.totalPages > 0 && target > pageMeta.totalPages) return;
  if (target < 1) return;
  recentPageLoading = true;
  ids.recentPrevPage.disabled = true;
  ids.recentNextPage.disabled = true;
  try {
    await ensureRecentRowsForPage(target);
    recentPage = target;
    lastRecentRenderKey = "";
    const latestRows = isExperimentAggregateScope(recentDataScope) ? strategyTables?.recent_trades || [] : recentRows;
    renderRecentTrades(latestRows, { force: true });
  } finally {
    recentPageLoading = false;
  }
}

async function changeSampleRecentPage(step) {
  if (sampleRecentLoading) return;
  const totalPages = sampleRecentTotalPages(sampleRecentMeta);
  const current = Math.min(Math.max(1, Number(sampleRecentPage) || 1), Math.max(1, totalPages));
  const target = current + step;
  if (target < 1) return;
  if (totalPages > 0 && target > totalPages) return;
  sampleRecentPage = target;
  await loadSampleCandidates({ renderLoading: true, localOnly: true });
}

function renderAll(data = latestStatus, options = {}) {
  if (data) pendingRenderData = data;
  pendingRenderOptions = {
    force: Boolean(pendingRenderOptions.force || options.force),
    forceChart: Boolean(pendingRenderOptions.forceChart || options.forceChart),
    forceOpen: Boolean(pendingRenderOptions.forceOpen || options.forceOpen),
    forceOrder: Boolean(pendingRenderOptions.forceOrder || options.forceOrder),
  };
  if (!pageVisible && !pendingRenderOptions.force) return;
  if (renderQueued) return;
  renderQueued = true;
  window.requestAnimationFrame(() => {
    renderQueued = false;
    const nextData = pendingRenderData || latestStatus;
    const nextOptions = pendingRenderOptions;
    pendingRenderData = null;
    pendingRenderOptions = {};
    renderAllNow(nextData, nextOptions);
  });
}

function renderAllNow(data = latestStatus, options = {}) {
  if (!data) return;
  if (activeAppPage === "copy" || activeAppPage === "kelly" || activeAppPage === "status") {
    // These pages render their own data. Only the common runtime controls use the BTC snapshot.
    renderRuntime(data.runtime);
    return;
  }
  refreshExitSettlePaper();
  if (activeAppPage === "bot") window.FirstStrongPaper?.refresh();
  window.ManagedLiveUI?.render(data);
  const growthScope = parseAccountScope(accountScope);
  const forecastId = growthScope.scope === "experiment" && isForecastPaperStrategy(growthScope.variantId)
    ? growthScope.variantId : null;
  window.ForecastObservationsUI?.sync(forecastId, selectedAccountVariant(data)?.combo);
  window.PaperGrowthUI?.sync({
    paper: !window.ManagedLiveUI?.active(data) && growthScope.scope !== "live" && !isFirstStrongScope(accountScope)
      && !isCrossingPaperStrategy(growthScope.variantId),
    strategyId: growthScope.variantId || "MAIN",
  });
  for (const [menu, scope] of [[ids.openFieldOptions, openDataScope], [ids.orderFieldOptions, orderDataScope], [ids.recentFieldOptions, recentDataScope]]) {
    const details = menu?.closest("details");
    if (details) details.hidden = isFirstStrongScope(scope);
  }
  renderRuntime(data.runtime);
  renderPaperExecution(data.runtime);
  renderLivePanel(data);
  renderAccountScope(data);
  renderMetrics(selectedAccountMetrics(data));
  renderMarket(data);
  renderStrategyExperiments(data.runtime);
  renderSampleProgress(data.runtime);
  if (strategyExperimentViewActive() && !strategyTablesLoading) {
    loadStrategyExperimentTables(false).catch(showError);
  }
  const openRows = scopedOpenRows(openDataScope, data);
  renderOpenTrades(openRows, openDataScope, { force: Boolean(options.force || options.forceOpen) });
  const useStatusOrders = isMainScope(orderDataScope) && orderStatusFilter === "all" && !orderRows.length;
  const visibleOrderRows = isExperimentAggregateScope(orderDataScope)
    ? strategyTables?.recent_orders || []
    : useStatusOrders ? data.recent_orders || [] : orderRows;
  renderRecentOrders(visibleOrderRows, {
    force: Boolean(options.force || options.forceOrder),
    scope: orderDataScope,
    meta: isExperimentAggregateScope(orderDataScope)
      ? strategyTables?.recent_orders_meta || {}
      : useStatusOrders ? data.recent_orders_meta || orderMeta : orderMeta,
  });
  const useStatusRecentTrades = isMainScope(recentDataScope) && !recentFilterActive() && !recentRows.length;
  const visibleRecentRows = isExperimentAggregateScope(recentDataScope)
    ? strategyTables?.recent_trades || []
    : useStatusRecentTrades ? data.recent_trades || [] : recentRows;
  renderRecentTrades(visibleRecentRows || [], {
    scope: recentDataScope,
    meta: isExperimentAggregateScope(recentDataScope)
      ? strategyTables?.recent_trades_meta || {}
      : useStatusRecentTrades ? data.recent_trades_meta || recentMeta : recentMeta,
    summary: isExperimentAggregateScope(recentDataScope)
      ? strategyTables?.recent_trades_summary || {}
      : useStatusRecentTrades ? data.recent_trades_summary || recentSummary : recentSummary,
  });
  const now = Date.now();
  if (options.forceChart || now - lastChartRenderMs >= CHART_RENDER_INTERVAL_MS) {
    const currentPoint = selectedAccountCurrentPoint(data);
    currentChartRows = buildChartRows(currentPoint ? [currentPoint] : []);
    drawChart(currentChartRows);
    lastChartRenderMs = now;
  }
}

function scopedOpenRows(scope, data = latestStatus) {
  if (isFirstStrongScope(scope)) return window.FirstStrongPaper.openTrades;
  if (isExitSettleScope(scope)) return exitSettlePaper?.variant?.open_trades || [];
  if (isLiveScope(scope)) {
    const parsed = parseAccountScope(scope);
    const active = normalizeLiveRealStrategyId(data?.runtime?.live_trading?.variant_id || data?.runtime?.live_trading?.variant?.variant_id);
    return parsed.variantId === active ? data?.runtime?.live_trading?.open_trades || [] : [];
  }
  if (isLivePaperScope(scope)) {
    const parsed = parseAccountScope(scope);
    if (parsed.variantId === "SINGLE_FAK_REAL_PAPER_STOP_WIN") {
      return data?.runtime?.live_paper_stop_win_trading?.open_trades || [];
    }
    return data?.runtime?.live_paper_trading?.open_trades || [];
  }
  if (isExperimentAggregateScope(scope)) {
    return strategyTables?.open_trades || [];
  }
  if (isExperimentVariantScope(scope)) {
    const variantId = parseAccountScope(scope).variantId;
    return (strategyTables?.open_trades || []).filter((row) => row.variant_id === variantId);
  }
  return data?.open_trades || [];
}

function applyMarket(market) {
  if (!market?.slug) return;
  const previous = activeMarket;
  const sameMarket = previous?.slug === market.slug;
  const tokenChanged = previous?.up_token !== market.up_token || previous?.down_token !== market.down_token;
  const incomingTarget = marketTargetPrice(market);
  const previousTarget = marketTargetPrice(previous);
  activeMarket = sameMarket
    ? { ...previous, ...market, target_price: incomingTarget ?? previousTarget ?? market.target_price }
    : market;

  const officialTarget = marketTargetPrice(activeMarket);
  if (officialTarget != null) {
    priceState = {
      ...priceState,
      target_price: officialTarget,
      target_price_source: "market.target_price",
      target_price_fallback: false,
      target_price_updated_ms: Date.now(),
    };
  } else if (!sameMarket) {
    priceState = {
      ...priceState,
      target_price: null,
      target_price_source: null,
      target_price_fallback: false,
      target_price_updated_ms: null,
    };
  }

  if (!sameMarket || tokenChanged) {
    quotes = {};
    resetRealtimeSignalForMarket(activeMarket);
    if (btcRuntimePaused) return;
    connectMarketSocket();
  }
}

function connectMarketSocket() {
  if (btcRuntimePaused || usesSharedMarketInputs()) return;
  if (!activeMarket?.up_token || !activeMarket?.down_token) return;
  if (marketSocket) marketSocket.close();
  if (marketPing) clearInterval(marketPing);
  marketWsStatus = "connecting";
  const socket = new WebSocket(MARKET_WS);
  marketSocket = socket;
  socket.onopen = () => {
    if (socket !== marketSocket) return;
    marketWsStatus = "connected";
    socket.send(JSON.stringify({
      type: "market",
      assets_ids: [activeMarket.up_token, activeMarket.down_token],
      custom_feature_enabled: true,
    }));
    socket.send("PING");
    marketPing = setInterval(() => {
      if (socket === marketSocket && socket.readyState === WebSocket.OPEN) socket.send("PING");
    }, MARKET_PING_MS);
    postSnapshotSoon(true);
  };
  socket.onmessage = (event) => {
    if (btcRuntimePaused) return;
    const message = parseMessage(event.data);
    if (!message) return;
    if (message.event_type === "book") {
      const side = tokenSide(message.asset_id);
      if (side) updateQuote(side, {
        token_id: message.asset_id,
        best_bid: bestBid(message.bids)?.price,
        best_ask: bestAsk(message.asks)?.price,
        bid_size: bestBid(message.bids)?.size,
        ask_size: bestAsk(message.asks)?.size,
        bids: normalizeBookLevels(message.bids, true),
        asks: normalizeBookLevels(message.asks, false),
        source: "market-ws-book",
      });
      recordRealtimeMarketEvent(message, { side });
    } else if (message.event_type === "best_bid_ask") {
      const side = tokenSide(message.asset_id);
      if (side) updateQuote(side, {
        token_id: message.asset_id,
        best_bid: message.best_bid,
        best_ask: message.best_ask,
        source: "market-ws-best",
      });
      recordRealtimeMarketEvent(message, { side, price: message.best_ask ?? message.best_bid });
    } else if (message.event_type === "price_change") {
      for (const change of message.price_changes || []) {
        const side = tokenSide(change.asset_id);
        if (side) updateQuote(side, {
          token_id: change.asset_id,
          best_bid: change.best_bid,
          best_ask: change.best_ask,
          source: "market-ws-price-change",
        });
        recordRealtimeMarketEvent(
          { ...message, asset_id: change.asset_id, event_type: "price_change" },
          { side, price: change.best_ask ?? change.best_bid },
        );
      }
    } else if (message.event_type === "last_trade_price") {
      recordRealtimeMarketEvent(message, { side: tokenSide(message.asset_id), price: message.price, size: message.size });
    } else if (message.event_type === "market_resolved") {
      recordRealtimeMarketEvent(message);
      postSnapshotSoon(true);
    }
    renderAll();
    postSnapshotSoon();
  };
  socket.onclose = () => {
    if (socket !== marketSocket) return;
    marketWsStatus = "closed";
    if (marketPing) clearInterval(marketPing);
    if (btcRuntimePaused) return;
    setTimeout(connectMarketSocket, 1500);
  };
  socket.onerror = () => {
    if (socket !== marketSocket) return;
    marketWsStatus = "error";
  };
}

function connectPriceSocket() {
  if (btcRuntimePaused || usesSharedMarketInputs()) return;
  if (priceSocket && priceSocket.readyState <= 1) return;
  if (pricePing) clearInterval(pricePing);
  priceWsStatus = "connecting";
  const socket = new WebSocket(RTDS_WS);
  priceSocket = socket;
  socket.onopen = () => {
    if (socket !== priceSocket) return;
    priceWsStatus = "connected";
    untaggedPriceBatchCount = 0;
    socket.send(JSON.stringify({
      action: "subscribe",
      subscriptions: [
        { topic: "crypto_prices_chainlink", type: "*", filters: "{\"symbol\":\"btc/usd\"}" },
        // RTDS 的 btcusdt filter 只稳定返回首批，空 filter 后在本地只接收 BTC 更新。
        { topic: "crypto_prices", type: "update", filters: "" },
      ],
    }));
    pricePing = setInterval(() => {
      if (socket === priceSocket && socket.readyState === WebSocket.OPEN) socket.send("PING");
    }, RTDS_PING_MS);
  };
  socket.onmessage = (event) => {
    if (btcRuntimePaused) return;
    const message = parseMessage(event.data);
    if (!message) return;
    processPriceMessage(message);
    renderAll();
    postSnapshotSoon();
  };
  socket.onclose = () => {
    if (socket !== priceSocket) return;
    priceWsStatus = "closed";
    if (pricePing) clearInterval(pricePing);
    if (btcRuntimePaused) return;
    setTimeout(connectPriceSocket, 1500);
  };
  socket.onerror = () => {
    if (socket !== priceSocket) return;
    priceWsStatus = "error";
  };
}

function connectOkxSocket() {
  if (btcRuntimePaused || usesSharedMarketInputs()) return;
  if (okxSocket && okxSocket.readyState <= 1) return;
  if (okxPing) clearInterval(okxPing);
  okxWsStatus = "connecting";
  const socket = new WebSocket(OKX_WS);
  okxSocket = socket;
  socket.onopen = () => {
    if (socket !== okxSocket) return;
    okxWsStatus = "connected";
    socket.send(JSON.stringify({
      op: "subscribe",
      args: [{ channel: "tickers", instId: "BTC-USDT" }],
    }));
    okxPing = setInterval(() => {
      if (socket === okxSocket && socket.readyState === WebSocket.OPEN) socket.send("ping");
    }, OKX_PING_MS);
  };
  socket.onmessage = (event) => {
    if (btcRuntimePaused) return;
    if (event.data === "pong") return;
    const message = parseMessage(event.data);
    if (!message) return;
    processOkxMessage(message);
    renderAll();
    postSnapshotSoon();
  };
  socket.onclose = () => {
    if (socket !== okxSocket) return;
    okxWsStatus = "closed";
    if (okxPing) clearInterval(okxPing);
    if (btcRuntimePaused) return;
    setTimeout(connectOkxSocket, 1500);
  };
  socket.onerror = () => {
    if (socket !== okxSocket) return;
    okxWsStatus = "error";
  };
}

function connectBinanceMarketSocket() {
  if (btcRuntimePaused || usesSharedMarketInputs()) return;
  if (binanceMarketSocket && binanceMarketSocket.readyState <= 1) return;
  binanceMarketWsStatus = "connecting";
  const socket = new WebSocket(BINANCE_MARKET_WS);
  binanceMarketSocket = socket;
  socket.onopen = () => {
    if (socket !== binanceMarketSocket) return;
    binanceMarketWsStatus = "connected";
  };
  socket.onmessage = (event) => {
    if (btcRuntimePaused) return;
    const message = parseMessage(event.data);
    if (!message) return;
    processBinanceMarketMessage(message);
    renderAll();
    postSnapshotSoon();
  };
  socket.onclose = () => {
    if (socket !== binanceMarketSocket) return;
    binanceMarketWsStatus = "closed";
    if (btcRuntimePaused) return;
    setTimeout(connectBinanceMarketSocket, 1500);
  };
  socket.onerror = () => {
    if (socket !== binanceMarketSocket) return;
    binanceMarketWsStatus = "error";
  };
}

function processPriceMessage(message) {
  if (usesSharedMarketInputs()) return;
  const payload = message.payload || {};
  const topic = inferPriceTopic(message);
  const now = Date.now();
  const rows = Array.isArray(payload.data) ? payload.data : [payload];
  for (const row of rows) {
    const value = toNumber(row?.value);
    if (!row || value == null) continue;
    const symbol = row.symbol || payload.symbol;
    const symbolKey = String(symbol || "").toLowerCase().replace(/[^a-z0-9]/g, "");
    const ts = normalizeMs(row.timestamp || payload.timestamp || message.timestamp || now);
    if (topic === "crypto_prices_chainlink" || symbolKey === "btcusd") {
      priceState.chainlink = value;
      priceState.chainlink_updated_ms = ts;
      priceState.source = "polymarket-rtds-chainlink";
      recordRealtimePriceEvent("chainlink", value, ts);
      if (!marketTargetPrice(activeMarket) && !priceState.target_price && activeMarket?.start_ts && Math.abs(ts - activeMarket.start_ts * 1000) <= 20_000) {
        priceState.target_price = value;
        priceState.target_price_source = "rtds-chainlink-fallback";
        priceState.target_price_fallback = true;
        priceState.target_price_updated_ms = ts;
      }
    } else if (topic === "crypto_prices" && symbolKey === "btcusdt") {
      priceState.binance = value;
      priceState.binance_updated_ms = now;
      if (!priceState.source) priceState.source = "polymarket-rtds-binance";
      recordRealtimePriceEvent("polymarket-binance", value, now);
    }
  }
}

function processOkxMessage(message) {
  if (usesSharedMarketInputs()) return;
  const rows = Array.isArray(message.data) ? message.data : [];
  for (const row of rows) {
    const value = toNumber(row?.last);
    if (value == null) continue;
    priceState.okx = value;
    priceState.okx_updated_ms = normalizeMs(row.ts || Date.now());
    priceState.okx_source = "okx-spot-ws";
    recordRealtimePriceEvent("okx", value, priceState.okx_updated_ms);
  }
}

function processBinanceMarketMessage(message) {
  if (usesSharedMarketInputs()) return;
  const value = toNumber(message.c || message.lastPrice);
  if (value == null) return;
  priceState.binance_market = value;
  priceState.binance_market_updated_ms = normalizeMs(message.E || Date.now());
  priceState.binance_market_source = "binance-spot-ws";
  recordRealtimePriceEvent("binance", value, priceState.binance_market_updated_ms);
}

function inferPriceTopic(message) {
  if (message.topic) return message.topic;
  const rows = Array.isArray(message.payload?.data) ? message.payload.data : [];
  if (!rows.length) return "";
  untaggedPriceBatchCount += 1;
  return untaggedPriceBatchCount === 1 ? "crypto_prices_chainlink" : "crypto_prices";
}

function updateQuote(side, row) {
  if (usesSharedMarketInputs()) return;
  quotes[side] = {
    ...quotes[side],
    ...row,
    outcome: side,
    best_bid: toNumber(row.best_bid),
    best_ask: toNumber(row.best_ask),
    bid_size: toNumber(row.bid_size),
    ask_size: toNumber(row.ask_size),
    updated_at_ms: Date.now(),
  };
}

function tokenSide(assetId) {
  if (!activeMarket) return null;
  if (String(assetId) === String(activeMarket.up_token)) return "Up";
  if (String(assetId) === String(activeMarket.down_token)) return "Down";
  return null;
}

function bestBid(levels) {
  return (levels || []).slice().sort((a, b) => Number(b.price) - Number(a.price))[0] || null;
}

function bestAsk(levels) {
  return (levels || []).slice().sort((a, b) => Number(a.price) - Number(b.price))[0] || null;
}

function normalizeBookLevels(levels, reverse) {
  return (levels || [])
    .map((level) => ({
      price: toNumber(level.price),
      size: toNumber(level.size),
    }))
    .filter((level) => level.price > 0 && level.price < 1 && level.size > 0)
    .sort((a, b) => reverse ? b.price - a.price : a.price - b.price)
    .slice(0, 50);
}

function parseMessage(data) {
  if (data === "PONG" || data === "PING") return null;
  try {
    const parsed = JSON.parse(data);
    return Array.isArray(parsed) ? parsed[0] : parsed;
  } catch (_) {
    return null;
  }
}

function postSnapshotSoon(force = false) {
  if (btcRuntimePaused) return;
  const now = Date.now();
  if (!force && now - lastSnapshotPostMs < SNAPSHOT_POST_MS) return;
  if (!claimSnapshotLeadership(now)) return;
  lastSnapshotPostMs = now;
  postSnapshot().catch(showError);
}

function claimSnapshotLeadership(now = Date.now()) {
  try {
    const raw = localStorage.getItem(SNAPSHOT_LEADER_KEY);
    const current = raw ? JSON.parse(raw) : null;
    if (current?.id && current.id !== TAB_ID && Number(current.expires_at || 0) > now) {
      return false;
    }
    localStorage.setItem(SNAPSHOT_LEADER_KEY, JSON.stringify({ id: TAB_ID, expires_at: now + SNAPSHOT_LEADER_TTL_MS }));
    return true;
  } catch (_) {
    return true;
  }
}

function releaseSnapshotLeadership() {
  try {
    const raw = localStorage.getItem(SNAPSHOT_LEADER_KEY);
    const current = raw ? JSON.parse(raw) : null;
    if (current?.id === TAB_ID) localStorage.removeItem(SNAPSHOT_LEADER_KEY);
  } catch (_) {
    return;
  }
}

async function postSnapshot() {
  if (btcRuntimePaused) return;
  if (!activeMarket) return;
  if (snapshotInFlight) return;
  snapshotInFlight = true;
  const officialTarget = marketTargetPrice(activeMarket);
  const snapshotPrice = {
    ...priceState,
    target_price: officialTarget,
    target_price_source: officialTarget == null ? null : "market.target_price",
    target_price_fallback: false,
    realtime_probability: realtimeDirectionProbability(Date.now()),
    actor_probability: snapshotActorProbability(),
  };
  try {
    const res = await fetch("/api/live-snapshot", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        market: activeMarket,
        target_price: officialTarget,
        target_price_source: officialTarget == null ? null : "market.target_price",
        price: snapshotPrice,
        quotes,
        market_ws_status: marketWsStatus,
        price_ws_status: priceWsStatus,
      }),
    });
    if (!res.ok) throw new Error(`snapshot HTTP ${res.status}`);
    await res.json();
  } finally {
    snapshotInFlight = false;
  }
}

function snapshotActorProbability() {
  return null;
}

function toNumber(value) {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function normalizeMs(value) {
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return Date.now();
  return parsed < 10_000_000_000 ? parsed * 1000 : parsed;
}

function showError(error) {
  ids.runtime.textContent = "异常";
  ids.runtime.classList.add("error");
  ids.lastTick.textContent = error.message;
}

function handleVisibilityChange() {
  pageVisible = document.visibilityState !== "hidden";
  if (!pageVisible) {
    closeStatusStream();
    if (statusRequest) statusRequest.controller.abort();
    statusRequest = null;
    return;
  }
  statusNeedsAuxiliary = true;
  maintainStatusConnection();
  if (latestStatus && !btcRuntimePaused) {
    connectPriceSocket();
    connectOkxSocket();
    connectBinanceMarketSocket();
    if (activeMarket?.up_token && activeMarket?.down_token) connectMarketSocket();
  }
  renderAll(latestStatus, { force: true, forceChart: true });
  loadPolymarketStatus(statusPageActive()).catch(handlePolymarketStatusError);
}

function handleChartMove(event) {
  const rect = ids.chart.getBoundingClientRect();
  chartHoverX = Math.max(0, Math.min(rect.width, event.clientX - rect.left));
  queueChartHoverDraw();
}

function handleChartLeave() {
  chartHoverX = null;
  ids.chartTooltip.hidden = true;
  queueChartHoverDraw();
}

function handleAccountScopeChange() {
  const previousAccount = accountScope;
  accountScope = ids.accountScopeSelect?.value || "main";
  const followsAccount = scope => hasSeparatePaperLedger(scope) || isCrossingPaperStrategy(scope);
  const syncScope = (kind, select, current) => {
    if ((followsAccount(accountScope) || (followsAccount(previousAccount) && current === previousAccount))
        && current !== accountScope) {
      select.value = accountScope;
      handleDataScopeChange(kind, accountScope);
    }
  };
  syncScope("open", ids.openDataScope, openDataScope);
  syncScope("order", ids.orderDataScope, orderDataScope);
  syncScope("recent", ids.recentDataScope, recentDataScope);
  equityCurveRows = [];
  equityCurveMeta = {};
  lastEquityCurveFetchMs = 0;
  chartHoverX = null;
  if (ids.chartTooltip) ids.chartTooltip.hidden = true;
  renderAll(latestStatus, { force: true, forceChart: true });
  loadEquityCurve(true).catch(showError);
}

function queueChartHoverDraw() {
  if (chartHoverQueued) return;
  chartHoverQueued = true;
  requestAnimationFrame(() => {
    chartHoverQueued = false;
    drawChart(currentChartRows);
  });
}

for (const navItem of ids.navItems || []) {
  navItem.addEventListener("click", () => setActiveAppPage(navItem.dataset.navPage));
}
ids.sampleVersion?.addEventListener("change", () => setSampleVersion(ids.sampleVersion.value));
ids.sampleRecentPrevPage?.addEventListener("click", () => changeSampleRecentPage(-1).catch(showError));
ids.sampleRecentNextPage?.addEventListener("click", () => changeSampleRecentPage(1).catch(showError));
ids.polymarketStatusRefresh?.addEventListener("click", () => {
  withButtonLoading(ids.polymarketStatusRefresh, () => loadPolymarketStatus(true)).catch(handlePolymarketStatusError);
});
bindLiveSettingsDirtyTracking();
bindLiveStopWinEstimate();
window.addEventListener("popstate", () => setActiveAppPage(locationAppPage(), { syncHash: false }));
window.addEventListener("first-strong-paper-update", () => {
  if (isFirstStrongScope(orderDataScope)) loadOrders(true).catch(showError);
  if (isFirstStrongScope(recentDataScope)) loadRecentTradesPage(true).catch(showError);
  renderAll(latestStatus, {forceChart:isFirstStrongScope(accountScope)});
});
window.addEventListener("hashchange", () => setActiveAppPage(locationAppPage(), { syncHash: false }));
setActiveAppPage(locationAppPage(), { syncHash: false });

ids.tickButton.addEventListener("click", () => runManualTick().catch(showError));
ids.btcRuntimeToggle?.addEventListener("click", () => toggleBtcRuntimePaused().catch(showError));
ids.paperPauseToggle?.addEventListener("click", () => togglePaperPause().catch(showError));
ids.liveEnabled?.addEventListener("change", () => saveLiveSettings({ enabled: ids.liveEnabled.checked }).catch(showError));
ids.liveStrategyId?.addEventListener("change", () => saveLiveStrategySelection().catch(showError));
ids.liveSettingsToggle?.addEventListener("click", (event) => {
  event.stopPropagation();
  toggleLiveSettingsPanel();
});
ids.liveSettingsPanel?.addEventListener("click", (event) => event.stopPropagation());
ids.marketConfigToggle?.addEventListener("click", (event) => {
  event.stopPropagation();
  toggleMarketConfigPanel();
});
ids.marketConfigPanel?.addEventListener("click", (event) => event.stopPropagation());
ids.marketPaperOrdersRefresh?.addEventListener("click", () => refreshMarketPaperOrders().catch(showError));
ids.marketCandidates?.addEventListener("click", (event) => {
  const target = event.target instanceof Element ? event.target : null;
  const button = target?.closest("[data-market-detail-slug]");
  if (!button) return;
  const slug = String(button.dataset.marketDetailSlug || "");
  if (!slug) return;
  marketSelectedCandidateSlug = marketSelectedCandidateSlug === slug ? "" : slug;
  marketCandidateLastRenderSignature = "";
  console.info("[market] 候选市场详情切换", { slug, expanded: marketSelectedCandidateSlug === slug });
  renderMarketScoutState();
});
ids.liveSaveSettings?.addEventListener("click", () => saveLiveSettings().catch(showError));
ids.liveReloadCredentials?.addEventListener("click", () => reloadLiveCredentials().catch(showError));
ids.livePreflight?.addEventListener("click", () => runLivePreflight().catch(showError));
ids.liveDoctor?.addEventListener("click", () => runLiveDoctor().catch(showError));
ids.liveOnce?.addEventListener("click", () => runLiveOnce().catch(showError));
ids.liveOpenOrdersRefresh?.addEventListener("click", () => refreshLiveOpenOrders().catch(showError));
ids.liveEmergencyStop?.addEventListener("click", () => liveEmergencyStop().catch(showError));
document.addEventListener("click", () => {
  if (liveSettingsOpen) setLiveSettingsOpen(false);
  if (marketConfigOpen) setMarketConfigOpen(false);
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && liveSettingsOpen) setLiveSettingsOpen(false);
  if (event.key === "Escape" && marketConfigOpen) setMarketConfigOpen(false);
});
ids.accountScopeSelect.addEventListener("change", handleAccountScopeChange);
document.addEventListener("click", event => {
  const button = event.target.closest("[data-exit-settle-account], [data-first-strong-account], [data-crossing-account]");
  if (!button) return;
  const scope = button.hasAttribute("data-crossing-account") ? "experiment:" + button.dataset.crossingAccount
    : button.hasAttribute("data-first-strong-account") ? "experiment:MAIN_FIRST_STRONG" : "experiment:" + EXIT_SETTLE_ID;
  if (!accountScopeOptions().some(option => option.value === scope)) return;
  ids.accountScopeSelect.value = scope;
  const view = document.getElementById("managed-data-view");
  view.value = "paper";
  view.dispatchEvent(new Event("change", {bubbles:true}));
  ids.accountScopeSelect.dispatchEvent(new Event("change"));
  ids.accountScopeSelect.scrollIntoView({block:"center"});
});
ids.strategyExperiments.addEventListener("click", (event) => {
  const forecastId = event.target.closest("[data-forecast-account]")?.dataset.forecastAccount;
  if (isForecastPaperStrategy(forecastId)) {
    ids.accountScopeSelect.value = `experiment:${forecastId}`;
    ids.accountScopeSelect.dispatchEvent(new Event("change"));
    requestAnimationFrame(() => document.getElementById("forecast-paper-panel")?.scrollIntoView({block: "start"}));
    return;
  }
  if (event.target.closest("[data-main-strategy]")) {
    ids.accountScopeSelect.value = "main";
    ids.accountScopeSelect.dispatchEvent(new Event("change"));
    return;
  }
  const button = event.target.closest("[data-experiment-id]");
  if (!button) return;
  event.stopPropagation();
  toggleExperimentDetail(String(button.dataset.experimentId || "")).catch(showError);
});
ids.recentOrders.addEventListener("click", (event) => {
  const cancelButton = event.target.closest("[data-cancel-order-id]");
  if (cancelButton) {
    event.stopPropagation();
    cancelButton.disabled = true;
    cancelOrder(Number(cancelButton.dataset.cancelOrderId)).catch((error) => {
      cancelButton.disabled = false;
      showError(error);
    });
    return;
  }
  const row = event.target.closest("tr[data-order-id]");
  if (!row) return;
  toggleOrderFills(Number(row.dataset.orderId)).catch(showError);
});
ids.openTrades.addEventListener("click", (event) => {
  const sellButton = event.target.closest("[data-live-sell-trade-id]");
  if (!sellButton) return;
  event.stopPropagation();
  const tradeId = Number(sellButton.dataset.liveSellTradeId);
  if (!confirmLiveSell(tradeId)) return;
  sellButton.disabled = true;
  sellLiveTrade(tradeId).catch((error) => {
    sellButton.disabled = false;
    showError(error);
  });
});
ids.orderPrevPage.addEventListener("click", () => changeOrderPage(-1).catch(showError));
ids.orderNextPage.addEventListener("click", () => changeOrderPage(1).catch(showError));
ids.orderStatusFilter.addEventListener("change", handleOrderStatusFilterChange);
ids.openDataScope.addEventListener("change", () => handleDataScopeChange("open", ids.openDataScope.value));
ids.orderDataScope.addEventListener("change", () => handleDataScopeChange("order", ids.orderDataScope.value));
ids.recentDataScope.addEventListener("change", () => handleDataScopeChange("recent", ids.recentDataScope.value));
bindCancelOrdersButton(ids.cancelCurrentOrders, "current_market");
bindCancelOrdersButton(ids.cancelAllOrders, "all");
ids.recentPrevPage.addEventListener("click", () => changeRecentPage(-1).catch(showError));
ids.recentNextPage.addEventListener("click", () => changeRecentPage(1).catch(showError));
ids.applyRecentFilter.addEventListener("click", () => applyRecentTradeFilter().catch(showError));
ids.resetRecentFilter.addEventListener("click", () => resetRecentTradeFilter().catch(showError));
ids.chart.addEventListener("mousemove", handleChartMove);
ids.chart.addEventListener("mouseleave", handleChartLeave);
bindProtectedTableInteraction("open");
bindProtectedTableInteraction("order");
bindProtectedLiveCopyInteraction("gate");
bindProtectedLiveCopyInteraction("terminal");
bindProtectedLiveCopyInteraction("market-terminal");
if (ids.marketSaveSettings) {
  ids.marketSaveSettings.addEventListener("click", () => saveMarketScoutSettings().catch(showError));
}
for (const element of Object.values(marketSettingElements())) {
  if (!element || element === ids.marketLiveAutoToggle) continue;
  element.addEventListener("input", markMarketSettingDirty);
  element.addEventListener("change", markMarketSettingDirty);
}
document.addEventListener("selectionchange", scheduleProtectedTableFlush);
document.addEventListener("selectionchange", scheduleProtectedLiveCopyFlush);
document.addEventListener("focusout", scheduleProtectedTableFlush);
document.addEventListener("focusout", scheduleProtectedLiveCopyFlush);
document.addEventListener("mouseup", scheduleProtectedTableFlush);
document.addEventListener("mouseup", scheduleProtectedLiveCopyFlush);
document.addEventListener("pointerup", scheduleProtectedTableFlush);
document.addEventListener("pointerup", scheduleProtectedLiveCopyFlush);

mountLedgerPagination(document);
initFieldOptions();
setRecentLoading(true);
maintainStatusConnection();
if (pageVisible) loadPolymarketStatus(false).catch(handlePolymarketStatusError);
setInterval(maintainStatusConnection, STATUS_POLL_MS);
setInterval(() => {
  if (!pageVisible) return;
  loadPolymarketStatus(false).catch(handlePolymarketStatusError);
}, POLYMARKET_STATUS_REFRESH_MS);
setInterval(() => {
  if (!pageVisible || !marketPageActive()) return;
  loadMarketLlmTerminal(false).catch(showError);
}, MARKET_LLM_TERMINAL_POLL_MS);
setInterval(() => {
  if (!pageVisible || !marketPageActive()) return;
  loadMarketScoutState(false).catch(showError);
}, MARKET_SCOUT_STATE_POLL_MS);
document.addEventListener("visibilitychange", handleVisibilityChange);
window.addEventListener("resize", () => renderAll(latestStatus, { force: true, forceChart: true }));
window.addEventListener("beforeunload", releaseSnapshotLeadership);
