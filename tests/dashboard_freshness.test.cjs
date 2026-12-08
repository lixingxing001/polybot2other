const { readFileSync } = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const { test } = require("node:test");

const staticDir = path.resolve(__dirname, "../src/polybot2other/static");

test("BTC Paper rows distinguish the current execution block, cash shortfall and normal wait per account", () => {
  const src = readFileSync(path.join(staticDir, "app.js"), "utf8");
  const reason = vm.runInNewContext(src.slice(src.indexOf("function paperStrategyReason("),
    src.indexOf("function renderExperimentRow(")) + "\npaperStrategyReason", {fmtMoneyCell: n => "$" + Number(n).toFixed(2)});
  const row = {metrics: {cash_balance: 2.82}, last_signal: {reason: "弱信号"}};
  const full = {...row, metrics: {cash_balance: 20}};
  const account = {rules: {stake_dollars: 20}, last_event: {code: "EXECUTION_WAIT", message: "市场协议待核对"}};
  assert.equal(reason(full, account), "市场协议待核对");
  assert.match(reason(row, account), /\$2.82.*\$20.00.*市场协议待核对/);
  const wait = {...account, last_event: {code: "SIGNAL_WAIT", message: "弱信号"}};
  assert.match(reason(row, wait), /模拟资金不足/);
  assert.equal(reason(full, wait), "弱信号");
  assert.equal(reason(row, undefined), "弱信号");
});

function liveStatus(deliveryAge, runtimeEnabled, executionState) {
  const env = {
    document: { addEventListener() {} }, window: {}, setInterval() {},
    statusDeliveryAgeMs: () => deliveryAge, statusServerNowMs: Date.now, accountScope: "main"
  };
  vm.runInNewContext(readFileSync(path.join(staticDir, "managed-live.js"), "utf8"), env);
  return env.window.ManagedLiveUI.execution({runtime: { managed_live: {
    runtime_enabled: runtimeEnabled,
    market_data: { observed_at: Date.now() / 1000 - 90 },
    variants: [{ variant_id: "MAIN", execution: {state: executionState, label: "等待入场条件"} }]
  } }});
}

test("a stale market timestamp does not declare a connected live service offline", () => {
  assert.equal(liveStatus(800, true, "waiting").state, "waiting");
  assert.equal(liveStatus(800, false, "off").label, "实盘已关闭");
});

test("a lost status feed preserves the last known hard-off setting and flags an unverified live account", () => {
  const off = liveStatus(16_000, false, "off");
  assert.equal(off.state, "off");
  assert.match(off.label, /上次确认/);
  for (const flag of [true, undefined]) {
    const live = liveStatus(16_000, flag, "waiting");
    assert.equal(live.state, "blocked");
    assert.equal(live.disconnected, true);
  }
});

function paperStatus(priceAge, deliveryAge) {
  const src = readFileSync(path.join(staticDir, "app.js"), "utf8");
  const code = src.slice(src.indexOf("function renderRuntime("), src.indexOf("function renderLivePanel("));
  const runtime = { dataset: {}, classList: { toggle() {} } };
  const env = {
    window: {}, ids: { runtime, lastTick: {} }, btcRuntimePaused: false,
    statusDeliveryAgeMs: () => deliveryAge, statusServerNowMs: Date.now,
    data: { market_input_alignment: { enabled: true, ready: true }, paper_price: priceAge == null
      ? {} : { chainlink: 60_000, chainlink_updated_ms: Date.now() - priceAge } }
  };
  vm.runInNewContext(code + "\nrenderRuntime(data);", env);
  return runtime;
}

test("Paper separately identifies a fresh price, a late price, no price, and a lost connection", () => {
  assert.equal(paperStatus(200, 200).dataset.state, "running");
  assert.equal(paperStatus(7_000, 200).textContent, "BTC 报价延迟");
  assert.match(paperStatus(null, 200).textContent, /报价/);
  assert.equal(paperStatus(7_000, 18_000).textContent, "页面正在重连");
});

const tailScript = readFileSync(path.join(staticDir, "tail-r1.js"), "utf8");
const tailState = vm.runInNewContext(tailScript.slice(
  tailScript.indexOf("const names ="), tailScript.indexOf("function updateActivity(")
) + "\nactivityState");
const tail = {
  heartbeat: 990, scheduled: {day: "current", cut: 1100}, rounds: [],
  observation: {day: "current", at: 950}, feed: {ok: true}
};

test("TAIL distinguishes a live preview, disconnected browser, stale worker, and stalled market feed", () => {
  assert.match(tailState(tail, 1000, false)[1], /盘前监测/);
  assert.match(tailState(tail, 1000, true)[1], /连接中断/);
  assert.match(tailState({...tail, heartbeat: 600}, 1000, false)[1], /心跳待确认/);
  assert.match(tailState({...tail, observation: {day:"current", at:700}}, 1000, false)[1], /扫描延迟/);
  assert.match(tailState({...tail, feed:{ok:false, message:"接口超时"}}, 1000, false)[2], /接口超时/);
  assert.match(tailState({...tail, observation:null}, 1000, false)[1], /等待本期行情/);
});

test("TAIL identifies the current decision and continues showing earlier orders and positions", () => {
  assert.match(tailState(tail, 1100, false)[1], /正在判断/);
  const withRound = (round) => tailState({...tail, rounds:[round]}, 1000, false)[1];
  assert.match(withRound({day:"older", status:"QUEUED", expires:1030}), /挂单排队/);
  assert.match(withRound({day:"older", status:"QUEUED", expires:970}), /核对成交/);
  assert.match(withRound({day:"older", status:"FILLED", filled:10, end_at:1100}), /跟踪持仓/);
  assert.match(withRound({day:"older", status:"EXPIRED", filled:3, end_at:990}), /官方结算/);
  assert.match(withRound({day:"older", status:"FILLED", filled:2, issue:"盘口延迟"}), /记录待核对/);
  assert.match(withRound({day:"current", status:"SKIPPED"}), /本期跳过/);
  assert.match(tailState({...tail, heartbeat:1310, rounds:[{day:"current", status:"SKIPPED"}]}, 1310, false)[1], /本期跳过/);
});

test("TAIL uses successful quote receipt time to detect a stalled three-second preview", () => {
  const current = {...tail, scheduled: {...tail.scheduled, event: "november"}, quote_interval: 3};
  const quote = {event: "november", ok: true, at: 999};
  assert.match(tailState(current, 1000, false, quote)[1], /盘前监测/);
  assert.match(tailState(current, 1012, false, quote)[1], /扫描延迟/);
  assert.match(tailState(current, 1000, false, {...quote, ok: false, message:"行情限流"})[2], /行情限流/);
});
