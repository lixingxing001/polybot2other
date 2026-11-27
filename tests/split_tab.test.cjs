const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const {test} = require("node:test");
const vm = require("node:vm");

const source = readFileSync(path.join(__dirname, "../src/polybot2other/static/split-tab.js"), "utf8");

class Element {
  constructor() { this.children = []; this.dataset = {}; }
  get textContent() { return this.children.map(child => child instanceof Element ? child.textContent : child).join(""); }
  set textContent(value) { this.children = [value]; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  removeAttribute() {}
  insertCell() { const cell = new Element(); this.append(cell); return cell; }
  insertRow() { return this.insertCell(); }
  createTBody() { return this.insertCell(); }
  createTHead() { return this.insertCell(); }
}

function dashboard() {
  const requests = [], timers = new Map(), nodes = new Map();
  let visibilityChange;
  const document = {
    hidden: false,
    addEventListener(name, listener) { if (name === "visibilitychange") visibilityChange = listener; },
    getElementById(id) {
      if (!nodes.has(id)) nodes.set(id, new Element());
      return nodes.get(id);
    },
    createElement() { return new Element(); },
  };
  const window = {};
  vm.runInNewContext(source, {
    document, window, AbortController, clearTimeout: timer => timers.delete(timer),
    setTimeout(fn, ms) { const timer = {}; timers.set(timer, {fn, ms}); return timer; },
    fetch(url, options) {
      return new Promise(resolve => requests.push({url, options, resolve}));
    },
  });
  return {requests, timers, nodes, select: window.SplitPaper.setVisible,
    background(value) { document.hidden = value; visibilityChange(); }};
}

test("split polling follows tab and window visibility and cancels before resuming", () => {
  const ui = dashboard();
  assert.equal(ui.requests.length, 0);
  ui.background(true);
  ui.select(true);
  assert.equal(ui.requests.length, 0);
  ui.background(false);
  ui.select(true);
  assert.equal(ui.requests.length, 1);
  const first = ui.requests[0];
  assert.equal(first.url, "/api/split-r1");
  assert.equal(first.options.method || "GET", "GET");
  ui.background(true);
  assert.equal(first.options.signal.aborted, true);
  ui.background(false);
  ui.select(false);
  assert.equal(ui.requests.length, 2);
  assert.equal(ui.requests[1].options.signal.aborted, true);
  ui.background(false);
  assert.equal(ui.requests.length, 2);
});

test("an old tab response cannot overwrite a new poll, and unavailable data stays unknown", async () => {
  const ui = dashboard();
  ui.select(true);
  ui.select(false);
  ui.select(true);
  ui.requests[0].resolve({ok: false});
  await new Promise(setImmediate);
  assert.equal(ui.nodes.size, 0);
  ui.requests[1].resolve({ok: false});
  await new Promise(setImmediate);
  assert.match(ui.nodes.get("split-status").textContent, /暂时连不上/);
  assert.equal(ui.nodes.has("split-accounts"), false);
  assert.equal([...ui.timers.values()].filter(t => t.ms === 5000).length, 1);
  ui.select(false);
  assert.equal(ui.timers.size, 0);
});

test("the comparison uses whole-market drawdown and shows fees, rebates and evidence of copy price differences", async () => {
  const ui = dashboard();
  ui.select(true);
  const now = Date.now();
  const copyFill = {arm: "copy", action: "BUY", at_ms: now, slug: "btc-updown-5m-1800000000", side: "Down",
    leader_price: 0.8, expected_price: 0.2, price: 0.205, effective_price: 0.208, price_gap: 0.008,
    observation_delay_ms: 2180, delay_ms: 3750};
  const snapshot = {mode: "PAPER_ONLY", strategy_id: "ARCSINE_SPLIT_PAPER_V1", positions: [],
    recent: [], copy_entries: [copyFill], accounts: [
      {id: "split", settled_events: 2, settled_pnl: -2, settled_drawdown: 3.5, fees: 0, rebates: 0, skipped: 1, unfilled_events: 2},
      {id: "copy", settled_events: 0, fees: .027, rebates: 0, signals: 5, skipped: 4}],
    settlements: [{arm: "split", settled_ms: now, slug: copyFill.slug, fees: 0, fills: 1, pnl: -2}]};
  ui.requests[0].resolve({ok: true, json: async () => snapshot});
  await new Promise(setImmediate);
  const comparison = ui.nodes.get("split-research").textContent;
  assert.match(comparison, /按逐场结算计算的最大回撤/);
  assert.match(comparison, /−\$2\.00\$3\.50\$0\.0000\$0\.00/);
  assert.match(comparison, /暂无结算样本\$0\.0270\$0\.00/);
  assert.match(comparison, /拆后整场未卖出 2 场/);
  assert.match(comparison, /纳入 5 笔卖出信号 · 跳过 4 笔/);
  assert.match(ui.nodes.get("split-settlements").textContent, /−\$2\.00/);
  assert.match(ui.nodes.get("split-copy-costs").textContent, /跌80¢20¢20.5¢20.8¢\+0.8¢2.18 秒3.75 秒/);
  ui.select(false);
});
