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

test("wallet history, Paper price bands, missing marks and paired exits have distinct meanings", async () => {
  const v = dashboard(), now = Date.now();
  const base = {slug:"test-market", title:"Will the event occur?", event:"event-a", outcome:"Yes"};
  v.select(true);
  v.requests[0].resolve({ok:true, json:async()=>({
    strategy_id:"JAMES_EVENT_PAPER_V1", mode:"PAPER_ONLY", as_of:Math.floor(now/1000),
    health:{ok:true,heartbeat_ms:now,activity_ms:now,books_ms:null,errors:[]},
    accounts:[{id:"hold",realized:0,unrealized:null,equity:null,missing_marks:1,settled_events:0},
      {id:"exit",realized:-2,settled_events:1,losses:1,settled_drawdown:2,avg_hold_seconds:120}],
    recent:[{...base,arm:"both",action:"SKIP",at_ms:now,reason:"买入加费后超出预算"}],
    positions:[{...base,arm:"hold",basis:9.57,bid:null,value:null,unrealized:null}],
    comparisons:[{...base,leader_price:.998,hold_pnl:null,exit_pnl:-2,status:"PARTIAL"}],
    bands:[{arm:"hold",band:"80_97",signals:2,entries:1,settled_events:0,settled_pnl:0}],
    source:{stats:{markets:920,realized:7300,economic_pnl:7455},
      history:[{...base,at:now/1000,side:"BUY",price:.998,size:550}],
      closed:{total:400,wins:389,losses:11,net:7300,bands:[]}},
  })});
  await new Promise(setImmediate);
  assert.match(v.text("status"), /正在监听/);
  assert.match(v.text("health"), /尚无成功取价记录/);
  assert.match(v.text("observation"), /买入加费后超出预算/);
  assert.match(v.text("accounts"), /缺少有效买价/);
  assert.match(v.text("positions"), /\$9\.57——/);
  assert.match(v.text("comparisons"), /99\.8¢—−\$2.00一组已退出/);
  assert.match(v.text("bands"), /80¢ 至 <97¢/);
  assert.match(v.text("source-summary"), /920 个市场/);
  assert.match(v.text("history"), /99\.8¢550/);
  assert.match(v.text("closed"), /全部已平仓位40097.25%38911/);
  assert.doesNotMatch(v.text("accounts"), /7,300|7,455/);
});
