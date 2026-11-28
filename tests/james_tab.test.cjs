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

test("the rolling event summary shows distinct results and the gap to entry, and waits on restart", async () => {
  const view = dashboard(), now = Date.now();
  const base = {strategy_id:"EVENT_VALUE_PAPER_V2",mode:"PAPER_ONLY",health:{},accounts:[],recent:[],positions:[]};
  const summary = {as_of_ms:now,window_seconds:90,checked_markets:3,active_outcomes:6,checked_outcomes:5,
    threshold:.002,groups:{ready:1,sample_short:2,out_of_scope:1,other:1},
    best:{title:"Result A",side:"No",at:now,event:"event-a",n:33,wins:33,weeks:14,edge:-.0672,
      p_lower:.9242,effective_price:.9914}};
  view.select(true);
  view.requests[0].resolve({ok:true,json:async()=>({...base,decision_window:summary})});
  await new Promise(setImmediate);
  assert.match(view.text("window"), /最近 90 秒.*3 个合约.*6 个结果中的 5 个/);
  assert.match(view.text("window"), /同类历史样本不足2.*可比较成本1/);
  assert.match(view.text("window"), /Result A.*No.*33 个事件中胜出 33 个.*14 周/);
  assert.match(view.text("window"), /92.42%.*99.14¢.*-6.72 个百分点.*还差 6.92 个百分点/);
  view.select(false); view.select(true);
  view.requests[1].resolve({ok:true,json:async()=>({...base,decision_window:{...summary,checked_outcomes:0,best:null}})});
  await new Promise(setImmediate);
  assert.match(view.text("window"), /90 秒尚无当前市场的判断/);
  assert.doesNotMatch(view.text("window"), /Result A/);
  view.select(false);
});

test("strict decisions and price-only fills use separate counts, cash and first execution", async () => {
  const v=dashboard(), now=Date.now();
  const first={event:"event-a",title:"Event A",side:"No",at:now,qty:5,price:.9,cost:4.52,fee:.02};
  v.select(true);
  v.requests[0].resolve({ok:true,json:async()=>({
    strategy_id:"EVENT_VALUE_PAPER_V2",mode:"PAPER_ONLY",health:{},recent:[],positions:[],
    counts:{buys:0,decisions:10,skips:10},accounts:[{id:"event",open_positions:0,marked_positions:0,fills:0}],
    price_benchmark:{start_ms:now-3000,first_fill:first,checked:2,missed:1,pending:0,open:1,settled:0,fills:1,cost:4.52,
      available:95.48,realized:0,unrealized:-.06,reserve:0,nav:99.94,recent:[
        {...first,state:"OPEN",limit:.9,reason:"第二次读取盘口",shares:5,pnl:null}
      ]},
  })});
  await new Promise(setImmediate);
  assert.match(v.text("health"),/严格组 \/ 高价基准模拟买入0 笔 \/ 1 笔/);
  assert.match(v.text("counts"),/严格组买入 0 笔 · 高价基准买入 1 笔/);
  assert.match(v.text("accounts"),/首笔模拟成交.*Event A.*5 份.*90¢.*\$4.52/);
  assert.match(v.text("accounts"),/第二次读取盘口/);
  assert.match(v.text("accounts"),/−\$0.06/);
  v.select(false);
});

test("a full price-only account shows held positions, priced exposure and budget exclusions above recent signals", async () => {
  const v = dashboard(), now = Date.now();
  const held = {event:"event-a", title:"Open market", side:"No", at:now, cost:4.05, shares:5};
  v.select(true);
  v.requests[0].resolve({ok:true, json:async()=>({
    strategy_id:"EVENT_VALUE_PAPER_V2", mode:"PAPER_ONLY", health:{}, counts:{buys:0}, recent:[], positions:[],
    accounts:[{id:"event", fills:0}], price_benchmark:{confirmation_retry_seconds:3, risk_room:.19, fills:18, open:18, pending:0,
      reserve:0, cost:79.81, available:20.19, settled:0, realized:0, unrealized:null, nav:null,
      marked_open:15, marked_value:61.05, marked_cost:66.92, budget_skips:154, execution_misses:2,
      open_positions:[{...held, value:3.10, unrealized:-.95}, {...held, title:"Waiting market", value:null, unrealized:null}],
      recent:[{...held, title:"Later signal", state:"MISSED", reason:"总持仓额度剩余 $0.19", capacity_blocked:true, limit:.82}]},
  })});
  await new Promise(setImmediate);
  const text = v.text("accounts");
  assert.match(text, /间隔至少 3 秒再查.*30 秒内第一份时间有效的盘口/);
  assert.match(text, /全账户剩余开仓额度\$0.19.*因额度不足未发单154.*进入确认后未成交2/);
  assert.match(text, /15 \/ 18 笔持仓.*\$61.05.*−\$5.87.*其余 3 笔待报价/);
  assert.match(text, /Open market.*−\$0.95.*Waiting market.*待足量报价.*最近入场判断.*Later signal.*额度不足 · 未发单/);
  v.select(false);
});
