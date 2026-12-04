const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const {test} = require("node:test");
const vm = require("node:vm");

const source = readFileSync(path.join(__dirname, "../src/polybot2other/static/split-tab.js"), "utf8");
const paperLimit = readFileSync(path.join(__dirname, "../src/polybot2other/static/paper-limit.js"), "utf8");

class Element {
  constructor() { this.children = []; this.dataset = {}; this.events = {}; }
  get textContent() { return this.children.map(child => child instanceof Element ? child.textContent : child).join(""); }
  set textContent(value) { this.children = [value]; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  removeAttribute() {}
  addEventListener(name, fn) { this.events[name] = fn; }
  insertCell() { const cell = new Element(); this.append(cell); return cell; }
  insertRow() { return this.insertCell(); }
  createTBody() { return this.insertCell(); }
  createTHead() { return this.insertCell(); }
}

function dashboard(withSettings = false) {
  const requests = [], timers = new Map(), nodes = new Map();
  let visibilityChange;
  const document = {
    hidden: false,
    addEventListener(name, listener) { if (name === "visibilitychange") visibilityChange = listener; },
    getElementById(id) {
      if (id === "split-limit-form" && !withSettings) return null;
      if (!nodes.has(id)) nodes.set(id, new Element());
      return nodes.get(id);
    },
    createElement() { return new Element(); },
  };
  const window = {};
  vm.runInNewContext(paperLimit + "\n" + source, {
    document, window, AbortController, clearTimeout: timer => timers.delete(timer),
    setTimeout(fn, ms) { const timer = {}; timers.set(timer, {fn, ms}); return timer; },
    fetch(url, options) {
      return new Promise(resolve => requests.push({url, options, resolve}));
    },
  });
  return {requests, timers, nodes, select: window.SplitPaper.setVisible, mountLimit: window.PaperLimit.mount,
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

test("per-market Paper limit requires an explicit save and refreshes preserve unsaved edits", async () => {
  const ui = dashboard(true);
  const input = ui.nodes.get("split-limit-input");
  const form = ui.nodes.get("split-limit-form");
  const endpoint = "/api/split-r1/settings";
  const result = value => ({ok: true, json: async () => ({limit_usd: value, min_usd: .01, max_usd: 100})});
  ui.select(true);
  const first = ui.requests.find(r => r.url === endpoint);
  first.resolve(result(10));
  await new Promise(setImmediate);
  assert.equal(input.value, "10.00");
  input.value = "12.34";
  input.events.input();
  ui.select(false); ui.select(true);
  ui.requests.filter(r => r.url === endpoint).at(-1).resolve(result(8));
  await new Promise(setImmediate);
  assert.equal(input.value, "12.34");
  assert.match(ui.nodes.get("split-limit-current").textContent, /\$8.00/);
  assert.equal(ui.requests.filter(r => r.options.method === "POST").length, 0);
  const saving = form.events.submit({preventDefault() {}});
  const post = ui.requests.at(-1);
  assert.equal(post.url, endpoint);
  assert.equal(post.options.method, "POST");
  assert.equal(post.options.headers["X-EdgePulse-Control"], "paper-limit");
  assert.deepEqual(JSON.parse(post.options.body), {limit_usd: 12.34});
  post.resolve(result(12.34));
  await saving;
  assert.match(ui.nodes.get("split-limit-feedback").textContent, /已保存 \$12.34/);
  const count = ui.requests.length;
  for (const value of ["0", "100.01", "2.345"]) {
    input.value = value;
    await form.events.submit({preventDefault() {}});
    assert.equal(ui.requests.length, count);
  }
  ui.select(false);
});

test("Kelly reads and writes its own per-order setting without changing the split market limit", async () => {
  const ui = dashboard(true);
  const kelly = ui.mountLimit("kelly", () => true);
  const snapshot = value => ({ok: true, json: async () => ({limit_usd: value, min_usd: .01, max_usd: 100})});
  const read = kelly.refresh();
  assert.equal(ui.requests[0].url, "/api/kelly-r1/settings");
  ui.requests[0].resolve(snapshot(10));
  await read;
  const input = ui.nodes.get("kelly-limit-input");
  assert.equal(input.value, "10.00");
  input.value = "0.01";
  input.events.input();
  const save = ui.nodes.get("kelly-limit-form").events.submit({preventDefault() {}});
  const post = ui.requests.at(-1);
  assert.equal(post.url, "/api/kelly-r1/settings");
  assert.equal(post.options.headers["X-EdgePulse-Control"], "paper-limit");
  assert.deepEqual(JSON.parse(post.options.body), {limit_usd:.01});
  post.resolve(snapshot(.01));
  await save;
  assert.match(ui.nodes.get("kelly-limit-feedback").textContent, /已保存 \$0.01/);
  assert.equal(ui.requests.length, 2);
  kelly.hide();
});

test("a failed Paper save verifies the actual setting while preserving an unsaved edit", async () => {
  const ui = dashboard(true);
  const limits = ui.mountLimit("kelly", () => true);
  const input = ui.nodes.get("kelly-limit-input");
  input.value = "5.01";
  input.events.input();
  const saved = ui.nodes.get("kelly-limit-form").events.submit({preventDefault() {}});
  ui.requests[0].resolve({ok:false});
  await saved;
  assert.equal(ui.requests[1].options.method || "GET", "GET");
  ui.requests[1].resolve({ok:true, json:async()=>({limit_usd:10, min_usd:.01, max_usd:100})});
  await new Promise(setImmediate);
  assert.equal(input.value, "5.01");
  assert.match(ui.nodes.get("kelly-limit-feedback").textContent, /当前已设 \$10.00，输入的修改尚未保存/);
  limits.hide();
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

test("the active wallet book includes its previous PnL and displays wallet fills and skips", async () => {
  const ui = dashboard();
  ui.select(true);
  const at = Date.now(), slug = "btc-updown-5m-1800000000";
  const snapshot = {mode:"PAPER_ONLY",strategy_id:"ARCSINE_SPLIT_COPY_PAPER_V3",resumed_ms:at,positions:[],
    health:{ok:true,heartbeat_ms:at,books_ms:at,wallet_ms:at},
    accounts:[{id:"copy",cash:117.53,realized:17.53,settled_events:26,fills:26,initial:100}],
    recent:[{arm:"copy",action:"SKIP",at_ms:at,slug,side:"Down",reason:"允许价格内份额不足"}],
    fills:[{arm:"copy",action:"BUY",at_ms:at,slug,side:"Down",price:.35,shares:10,reason:"按可见对边卖盘模拟买入"}],
    settlements:[{arm:"copy",settled_ms:at,slug,fees:.03,fills:1,pnl:3.25}]};
  ui.requests[0].resolve({ok:true,json:async()=>snapshot});
  await new Promise(setImmediate);
  const content = id => ui.nodes.get("split-" + id).textContent;
  assert.match(content("status"), /正在核对钱包净方向/);
  assert.match(content("accounts"), /旧跟单组 · arcsine-barrister.*已实现净盈亏.*17.53/);
  assert.match(content("settlements"), /3.25/);
  assert.match(content("fills"), /按可见对边卖盘模拟买入/);
  assert.match(content("decisions"), /允许价格内份额不足/);
  assert.equal(ui.nodes.has("split-directions"), false);
  assert.equal(ui.nodes.has("split-archive-account"), false);
  ui.select(false);
});
