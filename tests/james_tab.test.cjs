const assert = require("node:assert/strict");
const {test} = require("node:test");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const code = readFileSync(path.join(__dirname, "../src/polybot2other/static/james-tab.js"), "utf8");
class Element {
  children = [];
  dataset = {};
  classList = {toggle() {}};
  get textContent() { return this.children.map(c => c instanceof Element ? c.textContent : c).join(""); }
  set textContent(text) { this.children = [text]; }
  append(...parts) { this.children.push(...parts); }
  replaceChildren(...parts) { this.children = parts; }
  removeAttribute() {}
  insertCell() { const child = new Element(); this.append(child); return child; }
  insertRow() { return this.insertCell(); }
  createTHead() { return this.insertCell(); }
  createTBody() { return this.insertCell(); }
}
function dashboard() {
  const nodes = new Map(), requests = [], timers = new Set();
  let onVisibility;
  const document = {hidden: false, getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Element());
    return nodes.get(id);
  }, createElement: () => new Element(), addEventListener: (_, fn) => { onVisibility = fn; }};
  const window = {};
  vm.runInNewContext(code, {window, document, AbortController,
    setTimeout(fn) { timers.add(fn); return fn; }, clearTimeout: fn => timers.delete(fn),
    fetch(url, opts) { return new Promise(resolve => requests.push({url, opts, resolve})); },
  });
  return {requests, timers, select: window.JamesPaper.setVisible,
    text: id => nodes.get("james-" + id)?.textContent,
    hidden(value) { document.hidden = value; onVisibility(); }};
}

test("the James tab reads only its own endpoint while visible and ignores responses from an earlier visit", async () => {
  const view = dashboard();
  view.hidden(true); view.select(true);
  assert.equal(view.requests.length, 0);
  view.hidden(false); view.select(true);
  assert.equal(view.requests.length, 1);
  assert.equal(view.requests[0].url, "/api/james-paper");
  assert.equal(view.requests[0].opts.method || "GET", "GET");
  view.select(false);
  assert.equal(view.requests[0].opts.signal.aborted, true);
  view.select(true); view.requests[0].resolve({ok:false});
  await new Promise(setImmediate);
  assert.equal(view.text("status"), undefined);
  view.requests[1].resolve({ok:true, json:async()=>({mode:"LIVE"})});
  await new Promise(setImmediate);
  assert.match(view.text("status"), /暂时连不上/);
  assert.equal(view.text("accounts"), undefined);
  view.select(false);
  assert.equal(view.timers.size, 0);
});

test("the event model shows independent calibration samples, cost and advantage", async () => {
  const v = dashboard(), now = Date.now();
  const market = {slug:"test-market", title:"Will the event occur?", event:"event-a", side:"Yes"};
  const skip = {...market, at:now, decision:"SKIP", reason:"保守胜率低于含费价格", category:"政治",
    n:42, wins:38, p_estimate:38/42, p_lower:.80, ask:.879, effective_price:.885, edge:-.085};
  const buy = {...skip, decision:"BUY", edge:.012, cost:9.57, fee:.025, shares:11};
  v.select(true);
  v.requests[0].resolve({ok:true, json:async()=>({
    strategy_id:"EVENT_VALUE_PAPER_V2", mode:"PAPER_ONLY", as_of:Math.floor(now/1000),
    health:{ok:true,heartbeat_ms:now,scan_ms:now,history_ms:now-30000,market_count:56,sample_count:300,quoted_outcomes:4,checked_outcomes:11,in_progress:{book:2},errors:[]},
    accounts:[{id:"event",realized:-1.25,unrealized:null,nav:null,open_cost:9.57,open_positions:1,marked_positions:0,settled:1,settled_drawdown:1.25}],
    counts:{decisions:2,buys:1,skips:1}, recent:[skip,buy], fills:[buy],
    positions:[{...market,opened_ms:now-50000,cost:9.57,entry_price:.879,shares:11,bid:null,value:null,unrealized:null}],
    settlements:[{...market,opened_ms:now-300000,closed_ms:now,shares:2,cost:1.25,payout:0,net_pnl:-1.25}],
  })});
  await new Promise(setImmediate);
  assert.match(v.text("status"), /正在筛选/);
  assert.match(v.text("health"), /56 \/ 300/);
  assert.match(v.text("observation"), /保守胜率低于含费价格/);
  assert.match(v.text("observation"), /80%.*88.5¢.*-8.5 个百分点/);
  assert.match(v.text("recent"), /42 \/ 38/);
  assert.match(v.text("health"), /4 \/ 11/);
  assert.match(v.text("health"), /读取盘口 × 2/);
  assert.match(v.text("accounts"), /缺少足以卖出全仓的新鲜买盘/);
  assert.match(v.text("fills"), /\$9.57/);
  assert.match(v.text("settlements"), /−\$1.25/);
  assert.doesNotMatch(v.text("observation") + v.text("accounts"), /钱包|跟随/);
});

test("an older wallet-ledger response cannot be rendered as autonomous results", async () => {
  const view = dashboard();
  view.select(true);
  view.requests[0].resolve({ok: true, json: async () => ({
    strategy_id:"JAMES_EVENT_PAPER_V1",mode:"PAPER_ONLY",recent:[],positions:[],accounts:[{id:"hold"}],
  })});
  await new Promise(setImmediate);
  assert.match(view.text("status"), /暂时连不上/);
  assert.equal(view.text("accounts"), undefined);
});
