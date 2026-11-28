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

test("new direction decisions use BTC prices and the old copy book is only shown in the archive", async () => {
  const ui = dashboard();
  ui.select(true);
  const at = Date.now(), slug = "btc-updown-5m-1800000000";
  const archived = {arm:"copy", action:"BUY", at_ms:at, slug, side:"Down", price:.197, shares:30,reason:"旧组历史记录"};
  const snapshot = {mode:"PAPER_ONLY",strategy_id:"ARCSINE_SPLIT_PAPER_V2",positions:[],
    health:{ok:true,heartbeat_ms:at,books_ms:at,tape_ms:at,reference_ms:at},
    recent:[archived],accounts:[
      {id:"split",settled_events:2,settled_pnl:-2,settled_drawdown:3.5,fees:0,rebates:0,skipped:1,unfilled_events:2,
        calibration_from_start:1800000000,calibration_settled:0,calibration_pnl:0,current_split_budget:1.27},
      {id:"direction",settled_events:0,fees:.027,rebates:0,skipped:4}],
    direction_decisions:[{slug,at_ms:at,side:"Down",action:"BUY",reason:"含费优势合格",target_price:60000,reference_price:59900,
      reference_ms:at,seconds_left:62,samples:82,probability:.63,lower_bound:.55,ask:.49,all_in_price:.50,edge:.05,budget_usd:10}],
    archive:{account:{id:"copy",cash:125,realized:25},positions:[],settlements:[],recent:[archived]},
    settlements:[{arm:"split",settled_ms:at,slug,fees:0,fills:1,pnl:-2}]};
  ui.requests[0].resolve({ok:true,json:async()=>snapshot});
  await new Promise(setImmediate);
  const content = id => ui.nodes.get("split-" + id).textContent;
  assert.match(content("status"), /正在观察/);
  assert.match(content("research"), /−\$2.00\$3.50\$0.0000\$0.00/);
  assert.match(content("research"), /最近判断为跳过 4 场/);
  assert.match(content("accounts"), /本次调整后已结 0 场 · 净盈亏 待首场结算.*新场拟拆 \$1.27/);
  assert.match(content("directions"), /模拟买跌.*含费优势合格.*82.*63%55%49¢50¢\+5 个百分点/);
  assert.match(content("direction-last"), /模拟买跌/);
  assert.match(content("archive-account"), /\+\$25.00/);
  assert.match(content("archive-recent"), /旧组历史记录/);
  assert.doesNotMatch(content("accounts") + content("research") + content("fills"), /旧组历史记录|跟随|\+\$25.00/);
  ui.select(false);
});
