const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../src/polybot2other/static/tsamam-copy.js"), "utf8");
const liveUrl = "/api/tsamam-copy/live";
const turn = () => new Promise(setImmediate);
const reply = (data, ok = true) => ({ok, json: async () => data});
const state = (enabled, revision = 3) => ({
  mode: "LIVE_COPY", orders_enabled: enabled, revision, control_token: "mock-test-token",
  wallet_ready: true, address: "test", execution: {order_count: 0, pending_count: 0}
});

function setup() {
  class Element {
    constructor(tag) { this.tag = tag; this.handlers = {}; this.attrs = {}; this.dataset = {}; this.disabled = false; this.children = []; }
    addEventListener(key, cb) { this.handlers[key] = cb; }
    setAttribute(key, val) { this.attrs[key] = val; }
    removeAttribute(key) { delete this.attrs[key]; }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
    createTHead() { const head = new Element("thead"); this.append(head); return head; }
    createTBody() { const body = new Element("tbody"); this.append(body); return body; }
    insertRow() { const row = new Element("tr"); this.append(row); return row; }
    insertCell() { const td = new Element("td"); this.append(td); return td; }
    showModal() { this.open = true; }
    close() { this.open = false; }
  }
  const nodes = new Map(), requests = [], timers = new Map(), confirms = [];
  const document = {
    getElementById(key) {
      if (!nodes.has(key)) nodes.set(key, new Element());
      return nodes.get(key);
    },
    createElement(tag) { return new Element(tag); }
  };
  let answer = true;
  const window = {confirm(message) { confirms.push(message); return answer; }};
  vm.runInNewContext(source, {
    window, document, Node:Element, AbortController, clearTimeout: id => timers.delete(id),
    setTimeout(fn, ms) { const id = {}; timers.set(id, {fn, ms}); return id; },
    fetch(url, options) { return new Promise((resolve, reject) => requests.push({url, options, resolve, reject})); }
  });
  const button = nodes.get("copy-live-toggle");
  const reads = () => requests.filter(r => r.url === liveUrl);
  const writes = () => requests.filter(r => r.options.method === "POST");
  const click = () => button.handlers.click();
  const cycle = (period = 10000) => {
    const [id, timer] = [...timers].find(([, t]) => t.ms === period);
    timers.delete(id); timer.fn();
  };
  window.CopyPaper.setVisible(true);
  const paperReads = () => requests.filter(r => r.url === "/api/tsamam-copy");
  return {button, nodes, document, requests, reads, paperReads, writes, click, cycle, timers, confirms, answer: value => { answer = value; }};
}

test("only confirmed activation sends one strategy-scoped write with the server revision", async () => {
  const ui = setup();
  assert.equal(ui.button.disabled, true);
  ui.reads()[0].resolve(reply(state(false)));
  await turn();
  assert.equal(ui.button.attrs["aria-checked"], "false");
  assert.equal(ui.button.textContent, "开启实盘跟单");
  ui.answer(false); await ui.click();
  assert.equal(ui.writes().length, 0);
  ui.cycle();
  const oldRead = ui.reads().at(-1);
  ui.answer(true);
  const changing = ui.click();
  assert.equal(oldRead.options.signal.aborted, true);
  await ui.click();
  assert.equal(ui.writes().length, 1);
  const post = ui.writes()[0];
  assert.equal(post.url, liveUrl + "/settings");
  assert.equal(post.options.headers["X-Live-Control"], "mock-test-token");
  assert.deepEqual(JSON.parse(post.options.body), {enabled: true, revision: 3});
  post.resolve(reply(state(true, 4)));
  await changing;
  oldRead.resolve(reply(state(false)));
  await turn();
  assert.equal(ui.button.attrs["aria-checked"], "true");
  assert.equal(ui.button.textContent, "关闭实盘跟单");
  assert.equal(ui.confirms.length, 2);
});

test("a stale ON snapshot still allows stopping, never requires enable confirmation", async () => {
  const ui = setup();
  ui.reads()[0].resolve(reply({...state(true), wallet_ready: false, reason: "等待钱包核对"}));
  await turn();
  ui.cycle();
  ui.reads().at(-1).reject(Error("offline"));
  await turn();
  assert.equal(ui.button.disabled, false);
  assert.match(ui.nodes.get("copy-live-execution").textContent, /上次读取时已开启/);
  const stopping = ui.click();
  assert.equal(ui.confirms.length, 0);
  assert.deepEqual(JSON.parse(ui.writes()[0].options.body), {enabled: false, revision: 3});
  ui.writes()[0].resolve(reply({error: "设置已更新，请刷新"}, false));
  await stopping;
  assert.match(ui.nodes.get("copy-live-feedback").textContent, /设置已更新/);
  ui.reads().at(-1).resolve(reply(state(false, 4)));
  await turn();
  assert.equal(ui.button.attrs["aria-checked"], "false");
  assert.equal(ui.writes().length, 1);
});

test("an uncertain enable only rereads status and never resubmits automatically", async () => {
  const ui = setup();
  ui.reads()[0].resolve(reply(state(false)));
  await turn();
  const changing = ui.click();
  ui.writes()[0].reject(Error("timeout")); await changing;
  assert.equal(ui.button.attrs["aria-checked"], undefined);
  ui.reads().at(-1).resolve(reply(state(true, 4))); await turn();
  assert.equal(ui.button.attrs["aria-checked"], "true");
  assert.equal(ui.nodes.get("copy-live-feedback").textContent, "");
  assert.equal(ui.writes().length, 1);
});

test("activation and wallet card explain actual wallet sizing, exposure and first-buy minimum", async () => {
  const ui = setup();
  ui.reads()[0].resolve(reply({...state(false), cash: 749725, budget_basis: 749725,
    limits: {deploy: 599780}, leader_equity: 39_000_000_000,
    latest_buy: {leader_notional: 93_386_160, target: 1416}}));
  await turn();
  const plan = ui.nodes.get("copy-live-plan").textContent;
  ui.answer(false); await ui.click();
  for (const text of [plan, ui.confirms[0]]) {
    assert.match(text, /跟单本金随真实钱包现金更新/);
    assert.match(text, /每个账户独立计算.*共用钱包可用余额/);
    assert.match(text, /预留 20%，单一市场最多 10%，相关方向合计最多 25%/);
    assert.match(text, /首次实盘买入.*剩余额度内.*最小可成交单/);
    assert.match(text, /已有实盘买入成交后，后续买入按比例/);
    assert.match(text, /关闭后停止跟买和跟卖，保留已有持仓/);
  }
  const preview = ui.nodes.get("copy-live-example").textContent;
  assert.match(preview, /当前跟单本金 \$0\.749725/);
  assert.match(preview, /按当前比例试算 \$0\.001416/);
  assert.match(preview, /实盘支持 V1 和 V2 市场/);
  assert.equal(ui.writes().length, 0);
});

test("a response without budget fields never fabricates a cap and labels the source's $100 example", async () => {
  const ui = setup();
  ui.reads()[0].resolve(reply({...state(false), limits: {deploy: 599780}, leader_equity: 39_000_000_000,
    per_hundred: 1516}));
  await turn();
  assert.doesNotMatch(ui.nodes.get("copy-live-plan").textContent, /本金上限|\$100/);
  assert.match(ui.nodes.get("copy-live-example").textContent, /买入 \$100 时，按当前比例试算 \$0\.001516/);
});

const livePnl = ui => ui.nodes.get("copy-live-pnl").children.map(box => {
  const [label, amount, note] = box.children;
  return {label:label.textContent, value:amount.textContent, color:amount.className, note:note.textContent};
});

test("live PnL uses only the selected account's realized and marked open positions", async () => {
  const ui = setup();
  const other = {leader:"0x" + "42".repeat(20), leader_name:"Other", enabled:false};
  const own = [{...position, floating_pnl:2_497_510}, {...position, token:"456", floating_pnl:-695_000}];
  ui.reads()[0].resolve(reply({...held(own, {realized_pnl:-3_000_000}), accounts:[other],
    wallet_ready:false, all_positions:[...own, {...position, leader:other.leader, floating_pnl:80_000_000}]}));
  ui.paperReads()[0].resolve(reply(paperState([], {account:{realized:216_580_000, equity:1_224_700_000},
    rules:{initial:1_000_000_000}})));
  await turn();
  assert.deepEqual(livePnl(ui).map(p => [p.label,p.value,p.color]), [
    ["总盈亏","−$1.20","negative"],["持仓浮动盈亏","+$1.80","positive"],["已实现盈亏","−$3.00","negative"]
  ]);
  const picker = ui.nodes.get("copy-account-select");
  picker.value = other.leader;
  picker.handlers.change();
  assert.deepEqual(livePnl(ui).map(p => p.value), ["—","—","—"]);
  const get = ui.requests.find(r => r.url === liveUrl+"?leader="+other.leader);
  get.resolve(reply({...held([], {realized_pnl:4_250_000}), ...other, all_positions:own}));
  await turn();
  assert.deepEqual(livePnl(ui).map(p => p.value), ["+$4.25","$0.00","+$4.25"]);
  assert.equal(ui.writes().length,0);
});

test("an unpriced holding keeps live floating and total unknown while realized stays visible", async () => {
  const ui = setup();
  ui.reads()[0].resolve(reply({...held([position, {...position,token:"456",floating_pnl:null}], {realized_pnl:0}),
    as_of:Date.UTC(2026,11,5,12,0)/1000}));
  await turn();
  let pnl = livePnl(ui);
  assert.deepEqual(pnl.map(p => p.value), ["—","—","$0.00"]);
  assert.match(pnl[1].note,/缺少有效买价/);
  ui.cycle();
  ui.reads().at(-1).reject(Error("offline"));
  await turn();
  assert.match(livePnl(ui)[2].note,/上次读取.*20:00:00/);
  ui.cycle();
  ui.reads().at(-1).resolve(reply(held([], {realized_pnl:0})));
  await turn();
  pnl = livePnl(ui);
  assert.deepEqual(pnl.map(p => p.value), ["$0.00","$0.00","$0.00"]);
});

const position = {token:"123", title:"比赛胜负", outcome:"Yes", qty:10_000_000, basis:4_000_000,
  floating_pnl:1_200_000, mark_at:1_799_993_600};
const held = (positions = [position], extra = {}) => ({...state(false), execution:{positions, pending_count:0, ...extra}});
const quote = () => ({quote_id:"q1", token:"123", title:position.title, outcome:"Yes", held_qty:10_000_000,
  qty:8_000_000, limit_price:525_000, gross:4_200_000, fee:70_000, net:4_130_000, basis:3_200_000,
  pnl:930_000, expires_at:Date.now()/1000+25});
function walk(el) { return [el, ...el.children.flatMap(walk)]; }
function positionButton(ui) { return walk(ui.nodes.get("copy-live-holdings")).find(el => el.tag === "button"); }
const saleButton = (ui, name) => ui.nodes.get("copy-sell-" + name);
test("live PnL keeps verified exposure separate from unresolved external sales and other leaders", async () => {
  const ui = setup();
  const own = {...position, basis:2_150_426, qty:51_951_220, floating_pnl:2_109_574};
  const other = {leader:"0x" + "42".repeat(20), leader_name:"Other", enabled:false};
  const account = held([own], {realized_pnl:2_497_420, positions_pending:true});
  const view = {...account, accounts:[other], as_of:Date.UTC(2026,11,15,3,43,53)/1000,
    all_positions:[own, {...position, leader:other.leader, floating_pnl:80_000_000}]};
  ui.reads()[0].resolve(reply(view)); await turn();
  const primary = ui.nodes.get("copy-account-select").value;
  const review = {title:"历史持仓", outcome:"Yes", leaders:[primary,other.leader], leader_names:["Tsamam","Other"],
    wallet_qty:8843, ledger_qty:34648843, reason:"外部卖出的账户归属待核对"};
  ui.cycle();
  ui.reads().at(-1).resolve(reply({...view, position_reviews:[review,
    {...review, title:"其他市场", leaders:[other.leader], leader_names:["Other"]}]}));
  await turn();
  assert.deepEqual(livePnl(ui).map(p => [p.label,p.value]), [
    ["已核实盈亏小计","+$4.61"],["持仓浮动盈亏","+$2.11"],["已实现盈亏","+$2.50"]
  ]);
  assert.match(livePnl(ui)[0].note,/本账户有 1 个市场待核对，未计入/);
  assert.match(livePnl(ui)[1].note,/仅计已核实持仓/);
  assert.match(ui.nodes.get("copy-live-review-summary").textContent,/2 个市场/);
  ui.cycle(); ui.reads().at(-1).reject(Error("offline")); await turn();
  assert.match(livePnl(ui)[0].note,/上次读取.*11:43:53.*未计入/);
  assert.match(livePnl(ui)[1].note,/上次读取.*仅计已核实持仓/);
  ui.cycle();
  ui.reads().at(-1).resolve(reply(held([{...own, floating_pnl:-3_000_000}], {realized_pnl:2_497_420})));
  await turn();
  assert.equal(livePnl(ui)[0].label,"总盈亏");
  assert.deepEqual(livePnl(ui).map(p => p.value),["−$0.50","−$3.00","+$2.50"]);
  assert.equal(ui.writes().length,0);
});

test("pending external sales never turn missing prices or missing ledger values into zero", async () => {
  const ui = setup();
  ui.reads()[0].resolve(reply(held([{...position,floating_pnl:null}],{positions_pending:true,realized_pnl:0})));
  await turn();
  assert.deepEqual(livePnl(ui).map(p => p.value),["—","—","$0.00"]);
  assert.match(livePnl(ui)[1].note,/缺少有效买价/);
  ui.cycle();
  ui.reads().at(-1).resolve(reply(held([{...position,floating_pnl:-500_000}],{positions_pending:true})));
  await turn();
  assert.deepEqual(livePnl(ui).map(p => p.value),["—","−$0.50","—"]);
  assert.equal(ui.writes().length,0);
});

test("shared external sales show wallet shares once, unknown reads stay unknown, and review has no sell action", async () => {
  const ui = setup();
  const row = {title:"BTC 目标", outcome:"Yes", leader_names:["Tsamam","Berkaja"],
    wallet_qty:4408, ledger_qty:52164408, reason:"外部卖出的账户归属待核对"};
  const view = {...held([], {positions_pending:true, realized_pnl:100}), position_reviews:[row],
    all_history:[{title:row.title,outcome:"Yes",action:"EXTERNAL_SELL",tx:"0x"+"4".repeat(64),
      cash:8227710,qty:52160000,leader_name:"归属待核对"}]};
  ui.reads()[0].resolve(reply(view)); await turn();
  const cells = () => walk(ui.nodes.get("copy-live-review-rows"));
  assert.deepEqual(livePnl(ui).map(p => p.value), ["—","—","+$0.0001"]);
  assert.match(livePnl(ui)[1].note,/暂无已核实持仓/);
  assert.equal(positionButton(ui), undefined);
  assert.equal(cells().filter(el => el.textContent === "0.004408 份").length, 1);
  assert.ok(cells().some(el => el.textContent === "Tsamam、Berkaja"));
  assert.ok(!cells().some(el => el.tag === "button"));
  assert.ok(walk(ui.nodes.get("copy-live-history")).some(el => el.textContent === "钱包外部卖出"));
  ui.cycle(); ui.reads().at(-1).resolve(reply({...view, position_reviews:[{...row,wallet_qty:null}]})); await turn();
  assert.ok(cells().some(el => el.textContent === "待核对"));
  assert.ok(!cells().some(el => el.textContent === "0 份"));
  assert.equal(ui.writes().length, 0);
});

async function startQuote(ui) {
  ui.reads()[0].resolve(reply(held())); await turn();
  await positionButton(ui).handlers.click();
  const request = ui.writes().at(-1);
  assert.equal(request.url, liveUrl + "/sell/preview");
  assert.deepEqual(JSON.parse(request.options.body), {token:"123"});
  assert.equal(request.options.headers["X-Live-Control"], "mock-test-token");
  assert.equal(saleButton(ui,"dialog").open,true);
  assert.equal(saleButton(ui,"confirm").disabled,true);
  return request;
}

test("only an actual live position has an exit action, missing floating PnL remains unknown", async () => {
  const ui = setup();
  ui.reads()[0].resolve(reply(held([]))); await turn();
  assert.equal(positionButton(ui),undefined);
  assert.match(walk(ui.nodes.get("copy-live-holdings")).map(n=>n.textContent).join(" "),/暂无实盘跟单持仓/);
  ui.cycle(); ui.reads().at(-1).resolve(reply(held([{...position,floating_pnl:null,mark_at:null}]))); await turn();
  assert.equal(positionButton(ui).disabled,false);
  const cells=walk(ui.nodes.get("copy-live-holdings"));
  assert.equal(cells.find(n=>n.tag==="strong").textContent,"—");
  assert.ok(cells.some(n=>n.textContent==="暂无最新买价"));
});

test("sub-lot live positions keep their source and PnL, while exactly one lot stays in the main table", async () => {
  const ui = setup();
  const dust = {...position, qty:9_999, basis:5_000, floating_pnl:-250, mark_price:475_000};
  const other = {...position, leader:"0x" + "42".repeat(20), leader_name:"Berkaja", qty:10_000};
  ui.reads()[0].resolve(reply({...held([dust], {realized_pnl:0}), all_positions:[dust, other]}));
  ui.paperReads()[0].resolve(reply(paperState([{...paperPosition, shares:9_999}])));
  await turn();

  const main = ui.nodes.get("copy-live-holdings");
  const details = ui.nodes.get("copy-live-dust");
  const dustTable = ui.nodes.get("copy-live-dust-holdings");
  assert.equal(details.hidden, false);
  assert.ok(!details.open);
  assert.match(ui.nodes.get("copy-live-dust-summary").textContent, /不可卖零头.*1 笔/);
  assert.match(textOf(main), /Berkaja/);
  assert.match(textOf(main), /0\.01 份/);
  assert.doesNotMatch(textOf(main), /Tsamam/);
  assert.equal(positionButton(ui).disabled, false);
  assert.match(textOf(dustTable), /Tsamam/);
  assert.doesNotMatch(textOf(dustTable), /Berkaja/);
  for (const value of [dust.title, "Yes", "0.009999 份", "$0.00475", "$0.005", "47.5¢"]) {
    assert.ok(textOf(dustTable).includes(value), value);
  }
  assert.ok(!walk(dustTable).some(el => el.tag === "button"));
  assert.deepEqual(livePnl(ui).map(p => p.value), ["−$0.00025", "−$0.00025", "$0.00"]);
  assert.match(textOf(ui.nodes.get("copy-holdings")), /模拟测试.*模拟卖出/);
  assert.equal(ui.writes().length, 0);
});

test("dust-only positions remain inspectable across polling and the group disappears after settlement", async () => {
  const ui = setup();
  const dust = {...position, qty:1, basis:1, floating_pnl:0};
  ui.reads()[0].resolve(reply(held([dust]))); await turn();
  const main = ui.nodes.get("copy-live-holdings");
  const details = ui.nodes.get("copy-live-dust");
  assert.equal(main.hidden, true);
  assert.equal(details.hidden, false);
  details.open = true;

  ui.cycle();
  ui.reads().at(-1).resolve(reply(held([dust, {...dust, token:"456", qty:2}]))); await turn();
  assert.equal(details.open, true);
  assert.match(ui.nodes.get("copy-live-dust-summary").textContent, /2 笔/);
  assert.match(textOf(ui.nodes.get("copy-live-dust-holdings")), /0\.000002 份/);

  ui.cycle(); ui.reads().at(-1).resolve(reply(held([]))); await turn();
  assert.equal(details.hidden, true);
  assert.equal(main.hidden, false);
  assert.match(textOf(main), /暂无实盘跟单持仓/);
  assert.equal(ui.writes().length, 0);
});

test("live and paper holdings share columns and use their own quote units and exposure", async () => {
  const ui = setup();
  const markTime = Date.UTC(2026, 11, 4, 17, 4, 51) / 1000;
  const liveRow = {...position, qty:5_000_000, basis:2_492_490, mark_price:710_000, mark_at:markTime, floating_pnl:1_057_510};
  ui.reads()[0].resolve(reply(held([liveRow], {exposure:{groups:{"BTC·看跌":2_492_490}}})));
  ui.paperReads()[0].resolve(reply(paperState()));
  await turn();
  const liveNodes = walk(ui.nodes.get("copy-live-holdings"));
  const headers = nodes => nodes.filter(n => n.tag === "th").map(n => n.textContent);
  assert.deepEqual(headers(liveNodes), headers(walk(ui.nodes.get("copy-holdings"))));
  const cells = liveNodes.filter(n => n.tag === "td").map(n => textOf(n).trim());
  assert.equal(cells[1],"Tsamam");
  assert.match(cells[2], /\+\$1\.06\s+\+42\.43%/);
  assert.deepEqual(cells.slice(3, 8), ["$3.55", "$2.49249", "5 份", "71¢", "12/05 01:04:51"]);
  assert.match(ui.nodes.get("copy-live-exposure").textContent, /持仓与挂买占用 · BTC·看跌 \$2\.49/);
  ui.cycle();
  ui.reads().at(-1).reject(Error("offline"));
  await turn();
  assert.match(textOf(ui.nodes.get("copy-live-holdings")), /上次读取/);
  assert.equal(positionButton(ui).disabled, true);
});

test("partial manual sell preview on an auto-OFF wallet displays fee, PnL and limit, cancel sends no order", async () => {
  const ui = setup(), req = await startQuote(ui);
  req.resolve(reply(quote())); await turn();
  const figures = saleButton(ui,"figures").children.map(n => n.textContent);
  assert.deepEqual(figures, ["持仓份额","10 份","本次委托卖出","8 份","最低卖价","52.5¢","本次份额成本","$3.2",
    "预计卖出手续费","$0.07","预计扣费收入","$4.13","预计本次盈亏","+$0.93"]);
  assert.equal(saleButton(ui,"confirm").disabled,false);
  saleButton(ui,"cancel").handlers.click();
  await saleButton(ui,"confirm").handlers.click();
  assert.equal(saleButton(ui,"dialog").open,false);
  assert.equal(ui.writes().length,1);
});

test("changed holdings invalidate an open quote, and stale or mismatched quote cannot be submitted", async () => {
  const ui = setup(), req = await startQuote(ui);
  req.resolve(reply(quote())); await turn();
  ui.cycle();
  ui.reads().at(-1).resolve(reply(held([{...position,qty:7_000_000}]))); await turn();
  assert.equal(saleButton(ui,"confirm").disabled,true);
  await saleButton(ui,"confirm").handlers.click();
  assert.equal(ui.writes().length,1);
  const refreshing=saleButton(ui,"refresh").handlers.click();
  ui.writes().at(-1).resolve(reply({...quote(), expires_at:0}));
  await refreshing;
  assert.equal(saleButton(ui,"confirm").disabled,true);
  assert.equal(ui.writes().filter(r=>r.url.endsWith("/confirm")).length,0);
});

test("quote cannot be reused by a double click; a lost confirm response only rereads the durable order", async () => {
  const ui = setup(), req = await startQuote(ui);
  req.resolve(reply(quote())); await turn();
  const sending=saleButton(ui,"confirm").handlers.click();
  await saleButton(ui,"confirm").handlers.click();
  const sends=ui.writes().filter(r=>r.url.endsWith("/confirm"));
  assert.equal(sends.length,1);
  assert.deepEqual(JSON.parse(sends[0].options.body),{quote_id:"q1"});
  assert.equal(sends[0].options.headers["X-Live-Control"],"mock-test-token");
  sends[0].reject(Error("connection lost")); await sending;
  assert.match(saleButton(ui,"feedback").textContent,/尚未确认/);
  ui.reads().at(-1).resolve(reply(held([], {last_manual_sell:{quote_id:"q1",token:"123",title:position.title,
    outcome:"Yes",state:"FILLED",qty:8_000_000,net:4_130_000}}))); await turn();
  assert.match(saleButton(ui,"result").textContent,/已成交 8 份，扣费收入 \$4\.13/);
  assert.equal(saleButton(ui,"feedback").textContent,"");
  assert.equal(ui.writes().length,2);
});

test("cancelling a preview while the read is pending discards late results", async () => {
  const ui=setup(), req=await startQuote(ui);
  saleButton(ui,"cancel").handlers.click();
  req.resolve(reply(quote())); await turn();
  assert.equal(saleButton(ui,"dialog").open,false);
  assert.equal(saleButton(ui,"confirm").disabled,true);
  assert.equal(ui.writes().length,1);
});

const paperPosition = {token:"987654321012345678901234567890", title:"模拟测试", outcome:"No",
  shares:10_000_000, basis:4_000_000, mark:525000, mark_at:Date.now()};
const paperState = (holdings = [paperPosition], extra = {}) => ({
  strategy:"TSAMAM_COPY_PAPER_V1", mode:"PAPER_ONLY", paper_control_token:"paper-test-only",
  as_of:Date.now()/1000, start:1, last_poll:Date.now()/1000, account:{}, counts:{}, rules:{},
  recent:[], groups:[], holdings, fills:[], history:[], ...extra
});
const paperQuote = () => ({...quote(), mode:"PAPER_ONLY", quote_id:"paper-quote", token:paperPosition.token,
  title:paperPosition.title, outcome:paperPosition.outcome});
const paperButton = ui => walk(ui.nodes.get("copy-holdings")).find(el => el.tag === "button");
const textOf = el => walk(el).map(n => n.textContent).join(" ");

test("paper principal preserves edits across polls and saves once to the selected paper account", async () => {
  const ui = setup(), peer = {leader:"0x"+"23".repeat(20), leader_name:"Test", enabled:false};
  const data = paperState([], {paper_revision:3, paper_enabled:true, rules:{initial:1_000_000_000}, accounts:[peer]});
  ui.paperReads()[0].resolve(reply(data)); await turn();
  const input = ui.nodes.get("copy-principal-input"), save = ui.nodes.get("copy-principal-save");
  const submit = () => ui.nodes.get("copy-principal-form").handlers.submit({preventDefault(){}});
  assert.equal(input.value, "1000");
  assert.equal(save.disabled, true);
  input.value = "1500.000001"; input.handlers.input();
  ui.cycle(2500); ui.paperReads().at(-1).resolve(reply(data)); await turn();
  assert.equal(input.value, "1500.000001");
  const picker = ui.nodes.get("copy-account-select");
  picker.value = peer.leader; picker.handlers.change();
  assert.equal(input.disabled, true);
  const scopedRead = () => ui.requests.filter(r => r.url.endsWith("copy?leader="+peer.leader)).at(-1);
  scopedRead().resolve(reply({...data, wallet:peer.leader, paper_revision:0, rules:{initial:250_000_000}})); await turn();
  assert.equal(input.value, "250");
  input.value = "0.0000001"; input.handlers.input(); await submit();
  assert.equal(ui.writes().length, 0);
  input.value = "400.000001"; input.handlers.input();
  const saving = submit(); await submit();
  const post = ui.writes()[0];
  assert.equal(post.url, "/api/tsamam-copy/paper/settings");
  assert.equal(post.options.headers["X-Live-Control"], undefined);
  assert.deepEqual(JSON.parse(post.options.body), {leader:peer.leader, principal:400_000_001, revision:0});
  post.resolve(reply({mode:"PAPER_ONLY", leader:peer.leader, principal:400_000_001, paper_revision:1})); await saving;
  scopedRead().resolve(reply({...data, wallet:peer.leader, paper_revision:1, rules:{initial:400_000_001}})); await turn();
  assert.equal(input.value, "400.000001");
  assert.equal(save.disabled, true);
  assert.equal(ui.writes().length, 1);
});

async function startPaperQuote(ui) {
  ui.paperReads()[0].resolve(reply(paperState())); await turn();
  const b = paperButton(ui);
  assert.equal(b.textContent,"模拟卖出");
  assert.equal(b.disabled,false);
  b.handlers.click();
  const req = ui.writes().at(-1);
  assert.equal(req.url,"/api/tsamam-copy/paper/sell/preview");
  assert.deepEqual(JSON.parse(req.options.body),{token:paperPosition.token});
  assert.equal(req.options.headers["X-Paper-Control"],"paper-test-only");
  assert.equal(req.options.headers["X-Live-Control"], undefined);
  assert.match(saleButton(ui,"title").textContent,/模拟持仓/);
  assert.equal(saleButton(ui,"confirm").textContent,"确认模拟卖出");
  return req;
}

test("paper sale previews independently of a disconnected wallet; paper fill refreshes PnL, holdings and history", async () => {
  const ui = setup(), req = await startPaperQuote(ui), q = paperQuote();
  req.resolve(reply(q)); await turn();
  ui.reads()[0].reject(Error("wallet offline")); await turn();
  assert.equal(saleButton(ui,"confirm").disabled,false);
  const figures = textOf(saleButton(ui,"figures"));
  for (const value of ["10 份","8 份","52.5¢","$0.07","$4.13","+$0.93"]) assert.ok(figures.includes(value));
  const confirming = saleButton(ui,"confirm").handlers.click();
  await saleButton(ui,"confirm").handlers.click();
  const [confirm] = ui.writes().filter(r => r.url.endsWith("/confirm"));
  assert.equal(ui.writes().length,2);
  assert.equal(confirm.url,"/api/tsamam-copy/paper/sell/confirm");
  assert.equal(confirm.options.headers["X-Paper-Control"],"paper-test-only");
  assert.equal(confirm.options.headers["X-Live-Control"],undefined);
  assert.deepEqual(JSON.parse(confirm.options.body),{quote_id:q.quote_id});
  const receipt = {...q, state:"FILLED", pnl:900_000, net:4_100_000};
  confirm.resolve(reply(receipt)); await confirming;
  assert.match(ui.nodes.get("copy-paper-sell-result").textContent,/扣费收入 \$4\.1.*已实现盈亏 \+\$0\.9/);
  assert.equal(ui.paperReads().length,2);
  const fill = {title:q.title, outcome:q.outcome, side:"MANUAL_SELL", ms:Date.now(),
    price:q.limit_price, qty:q.qty, gross:q.gross, fee:q.fee, pnl:receipt.pnl};
  ui.paperReads()[1].resolve(reply(paperState([{...paperPosition,shares:2_000_000,basis:800_000}],
    {fills:[fill],last_manual_sell:receipt,account:{equity:100_900_000,realized:900_000},rules:{initial:100_000_000}})));
  await turn();
  assert.match(textOf(ui.nodes.get("copy-holdings")),/\$0\.8\s+2\s/);
  assert.match(textOf(ui.nodes.get("copy-fills")),/手动模拟卖出.*\+\$0\.90/);
  assert.match(textOf(ui.nodes.get("copy-metrics")),/已实现盈亏 \+\$0\.90/);
  assert.ok(ui.writes().every(r => r.url.includes("/paper/sell/")));
});

test("paper changes invalidate only paper quote, cancel and expired quotes never place an order", async () => {
  const ui = setup(), req = await startPaperQuote(ui);
  req.resolve(reply(paperQuote())); await turn();
  ui.cycle(2500); ui.paperReads().at(-1).resolve(reply(paperState([{...paperPosition,shares:8_000_000}]))); await turn();
  assert.equal(saleButton(ui,"confirm").disabled,true);
  const again = saleButton(ui,"refresh").handlers.click();
  ui.writes().at(-1).resolve(reply({...paperQuote(),held_qty:8_000_000,expires_at:0})); await again;
  assert.equal(saleButton(ui,"confirm").disabled,true);
  saleButton(ui,"cancel").handlers.click(); await saleButton(ui,"confirm").handlers.click();
  assert.equal(ui.writes().length,2);
  assert.ok(ui.writes().every(r => r.url.endsWith("/paper/sell/preview")));
});

test("lost paper response reconciles from paper ledger, and paper reads cannot invalidate a live quote", async () => {
  const ui = setup(), req = await startPaperQuote(ui), q = paperQuote();
  req.resolve(reply(q)); await turn();
  const sending = saleButton(ui,"confirm").handlers.click();
  ui.writes().at(-1).reject(Error("connection lost")); await sending;
  assert.match(ui.nodes.get("copy-paper-sell-feedback").textContent,/尚未确认/);
  const live = await startQuote(ui); live.resolve(reply(quote())); await turn();
  ui.paperReads().at(-1).resolve(reply(paperState([], {last_manual_sell:{...q,state:"FILLED"}}))); await turn();
  assert.equal(saleButton(ui,"confirm").disabled,false);
  assert.match(ui.nodes.get("copy-paper-sell-result").textContent,/已实现盈亏 \+\$0\.93/);
  assert.equal(ui.nodes.get("copy-paper-sell-feedback").textContent,"");
  assert.equal(paperButton(ui),undefined);
  assert.equal(ui.writes().filter(r=>r.url.endsWith("/confirm")).length,1);
  assert.equal(live.options.headers["X-Paper-Control"],undefined);
});

test("same token on two live accounts keeps the selected owner's quote and confirmation", async () => {
  const ui = setup(), other = "0x" + "53".repeat(20);
  const rows = [position, {...position, leader:other, leader_name:"Other"}];
  ui.reads()[0].resolve(reply({...held(), all_positions:rows})); await turn();
  const buttons = walk(ui.nodes.get("copy-live-holdings")).filter(e => e.tag === "button");
  assert.equal(buttons.length,2);
  buttons[1].handlers.click();
  let request = ui.writes().at(-1);
  assert.deepEqual(JSON.parse(request.options.body), {token:position.token, leader:other});
  request.resolve(reply({...quote(), leader:"another"})); await turn();
  assert.equal(saleButton(ui,"confirm").disabled,true);
  saleButton(ui,"refresh").handlers.click();
  ui.writes().at(-1).resolve(reply({...quote(), leader:other})); await turn();
  assert.equal(saleButton(ui,"confirm").disabled,false);
  const pending = saleButton(ui,"confirm").handlers.click();
  request = ui.writes().at(-1);
  assert.deepEqual(JSON.parse(request.options.body), {quote_id:"q1", leader:other});
  request.resolve(reply({quote_id:"q1",token:position.token,leader:other, state:"PENDING"}));
  await pending;
});

test("adding an account leaves both switches off and its paper switch only writes to paper", async () => {
  const ui = setup();
  const source = {leader:"0x" + "53".repeat(20), leader_name:"Other", enabled:false};
  ui.reads()[0].resolve(reply(state(true)));
  ui.paperReads()[0].resolve(reply(paperState([], {paper_enabled:true,paper_revision:0})));
  await turn();
  ui.document.getElementById("copy-account-input").value = "@Other";
  const adding = ui.nodes.get("copy-account-form").handlers.submit({preventDefault(){}});
  let req = ui.writes().at(-1);
  assert.equal(req.url, liveUrl+"/accounts");
  assert.deepEqual(JSON.parse(req.options.body), {account:"@Other"});
  req.resolve(reply(source)); await adding;
  assert.equal(ui.writes().length,1);
  const fresh = ui.requests.filter(r=>r.url.endsWith("leader="+source.leader));
  assert.equal(fresh.length,2);
  fresh.find(r=>r.url.includes("/live?")).resolve(reply({...state(false,0), ...source, accounts:[source]}));
  fresh.find(r=>!r.url.includes("/live?")).resolve(reply(paperState([], {
    wallet:source.leader,paper_enabled:false,paper_revision:0,accounts:[source]})));
  await turn();
  assert.equal(ui.button.attrs["aria-checked"],"false");
  const button = ui.nodes.get("copy-paper-toggle");
  assert.equal(button.attrs["aria-label"],"Other 模拟跟单");
  assert.equal(button.attrs["aria-checked"],"false");
  const changing=button.handlers.click();
  req=ui.writes().at(-1);
  assert.equal(req.url,"/api/tsamam-copy/paper/settings");
  assert.equal(req.options.headers["X-Live-Control"],undefined);
  assert.deepEqual(JSON.parse(req.options.body),{leader:source.leader, enabled:true, revision:0});
  req.resolve(reply({mode:"PAPER_ONLY",leader:source.leader,paper_enabled:true,paper_revision:1}));
  await changing;
  assert.equal(ui.button.attrs["aria-checked"],"false");
  assert.equal(ui.writes().length,2);
});
