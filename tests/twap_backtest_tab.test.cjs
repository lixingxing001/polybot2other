const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const staticDir = path.join(__dirname, "../src/polybot2other/static");
const js = readFileSync(path.join(staticDir, "twap-tab.js"), "utf8");
const limitJs = readFileSync(path.join(staticDir, "paper-limit.js"), "utf8");
const history = JSON.parse(readFileSync(path.join(staticDir, "twap-backtest.json"), "utf8"));
const strategy = "BTC_TWAP_LEAD_R2_PAPER_V1";
const url = "/api/twap-r2";
const settingsUrl = url + "/settings";
const historyUrl = "/static/twap-backtest.json";

class Element {
  children = [];
  dataset = {};
  get textContent() { return this.children.map(v => v instanceof Element ? v.textContent : v).join(""); }
  set textContent(s) { this.replaceChildren(s); }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  addEventListener(event, handler) { this[event] = handler; }
  removeAttribute(name) { if (name === "data-ok") delete this.dataset.ok; }
  insertCell() { const child = new Element(); this.append(child); return child; }
  insertRow() { return this.insertCell(); }
  createTHead() { return this.insertCell(); }
  createTBody() { return this.insertCell(); }
}

function leadReport() {
  const ts = Date.now(), slug = "btc-updown-5m-1795708800";
  return {strategy_id:strategy, mode:"PAPER_ONLY", as_of:ts/1000, market:{slug},
    rules:{max_per_round:10,entry_edge:.06,exit_edge:.03,confirm_ms:1000},
    health:{heartbeat_ms:ts,market_ok:true,books_ok:true,model_ok:true},
    participation:{observed_closed:253,entered_closed:3},
    model:{chainlink_p_up:.51,p_up:.55,p_down:.45,lead_source_ms:ts,lead_delta_dollars:1.2,lead_observed:true},
    account:{initial:1000,cash:997.25,equity:1001.24,realized:.07,unrealized:1.17,entries:1,early_exits:0,settlements:0},
    decisions:[{slug,at_ms:ts,action:"BUY",side:"Up",price:.44,edge:.07,reason:"独立新盘口确认"}],
    quotes:{Up:{bid:.40,ask:.43,source_ms:ts}},positions:[{slug,side:"Up",shares:5,basis:2.2}],
    trades:[{slug,action:"BUY",side:"Up",price:.43,shares:5,at_ms:ts}]};
}

async function open(payloads) {
  const nodes = new Map();
  const calls = [];
  const writes = [];
  const document = {hidden: false, addEventListener() {}, createElement: () => new Element(),
    getElementById(id) {
      if (!nodes.has(id)) nodes.set(id, new Element());
      return nodes.get(id);
    }};
  const window = {};
  const context = vm.createContext({window, document, AbortController, setTimeout() {}, clearTimeout() {},
    fetch: async (key, options) => {
      calls.push(key);
      if (key === settingsUrl) {
        if (options.method === "POST") {
          writes.push({key, ...options});
          payloads[key] = JSON.parse(options.body);
        }
        return {ok:true, json:async () => ({limit_usd:10,min_usd:.01,max_usd:100,...payloads[key]})};
      }
      return {ok:Boolean(payloads[key]), json:async () => payloads[key]};
    }});
  vm.runInContext(limitJs, context);
  vm.runInContext(js, context);
  window.TwapPaper.setVisible(true);
  await new Promise(setImmediate);
  return {get:id => document.getElementById("twap-" + id), calls, writes};
}

test("TWAP loads only L1 and renders its account, prices, positions and decisions", async () => {
  const {get, calls} = await open({[url]:leadReport(), [historyUrl]:history});
  assert.deepEqual(calls.sort(), [url, settingsUrl, historyUrl].sort());
  assert.match(get("lead-health").textContent, /前向模拟/);
  assert.match(get("lead-account").textContent, /可用现金\$997.25.*已实现盈亏\+\$0.07/);
  assert.match(get("lead-account").textContent, /开仓率（已结束市场）1.19%（3 \/ 253 场）/);
  assert.match(get("lead-inputs").textContent, /Chainlink 涨概率 51%.*L1 涨概率 55%/);
  assert.match(get("lead-evidence").textContent, /44¢.*7 个百分点.*40¢ \/ 43¢/);
  assert.match(get("model").textContent, /L1 涨概率55%.*L1 跌概率45%/);
  assert.match(get("positions").textContent, /涨5\$2.20/);
  assert.match(get("lead-trades").textContent, /模拟买入涨5/);
  assert.match(get("decisions").textContent, /独立新盘口确认/);
});

test("the L1 history includes all windows and is independent of a missing forward snapshot", async () => {
  const {get} = await open({[historyUrl]:history});
  assert.match(get("lead-health").textContent, /暂时连不上 L1/);
  assert.equal(get("lead-account").textContent, "");
  const rows = get("lead-windows").children[0].children[1].children;
  const compare = rows.map(row => row.children.map(cell => cell.textContent));
  assert.equal(rows.length, history.rows.length);
  assert.deepEqual(compare[2].slice(1, 6), ["基础","22","3","19","+$147.04"]);
  assert.deepEqual(compare[6].slice(1, 6), ["基础","22","4","18","−$50.27"]);
  assert.doesNotMatch(get("lead-history-note").textContent, /原版 R1/);
});

test("a failed history request can retry without reloading the forward account", async () => {
  const payloads = {[url]:leadReport(), [historyUrl]:{realized:-608.18}};
  const {get, calls} = await open(payloads);
  assert.match(get("lead-account").textContent, /模拟买入1/);
  assert.equal(get("backtest-retry").hidden, false);
  assert.equal(get("lead-windows").children.length, 0);
  payloads[historyUrl] = history;
  await get("backtest-retry").click();
  assert.equal(get("backtest-retry").hidden, true);
  assert.match(get("lead-windows").textContent, /\+\$147.04/);
  assert.deepEqual(calls, [settingsUrl, url, historyUrl, historyUrl]);
});

test("L1 form saves only its own limit and reads the saved amount when reopened", async () => {
  const payloads = {[url]:leadReport(), [historyUrl]:history};
  const {get, writes} = await open(payloads);
  const edit = get("limit-input");
  assert.equal(edit.value, "10.00");
  edit.value = "24.75";
  edit.input();
  await get("limit-form").submit({preventDefault() {}});
  assert.deepEqual(writes.map(w => [w.key, w.headers["X-EdgePulse-Control"], JSON.parse(w.body).limit_usd]),
    [[settingsUrl, "paper-limit", 24.75]]);
  assert.match(get("limit-feedback").textContent, /已保存 \$24.75/);
  assert.equal((await open(payloads)).get("limit-input").value, "24.75");
});

test("a different account identity never populates the forward ledger or history", async () => {
  const retired = "BTC_TWAP_R1_PAPER_V1";
  const {get} = await open({[url]:{...leadReport(),strategy_id:retired}, [historyUrl]:{...history,strategy_id:retired}});
  assert.match(get("lead-health").textContent, /暂时连不上 L1/);
  assert.equal(get("lead-account").textContent,"");
  assert.equal(get("backtest-retry").hidden, false);
  assert.equal(get("lead-windows").textContent,"");
});
