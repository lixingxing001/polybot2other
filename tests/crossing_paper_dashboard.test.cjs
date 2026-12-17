const {test} = require("node:test");
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = name => readFileSync(path.join(__dirname, "../src/polybot2other/static", name), "utf8");
const app = source("app.js");
const id = "MAIN_OPTIMIZED_CROSSING";
const scope = "experiment:" + id;

function appFunctions(env, names) {
  for (const name of names) {
    const match = app.match(new RegExp("^(?:async )?function " + name + "\\([\\s\\S]*?^}", "m"));
    assert.ok(match, name);
    vm.runInContext(match[0], env);
  }
}

function cardFixture() {
  const env = vm.createContext({money:new Intl.NumberFormat("en-US", {style:"currency", currency:"USD"}),
    cls:value=>value < 0 ? "negative" : ""});
  appFunctions(env, ["crossingPaperCard", "crossingBudgetReason", "paperStrategyReason", "toNumber", "fmtPctCell", "fmtMoneyCell", "fmtSignedMoneyCell", "fmtNumberCell", "safe"]);
  const account = {strategy_id:id, name:"主账户（优化版）· 现价先行", rules:{stake_dollars:5,max_open_trades:1,max_daily_loss:8},
    counts:{}, last_event:{message:"等待 <官方结算>"}};
  const variant = {variant_id:id, metrics:{initial_balance:100,cash_balance:100,realized_pnl:0,open_trades:0,open_risk:0}};
  return {account,variant,render:()=>env.crossingPaperCard(account,variant),reason:()=>env.paperStrategyReason(variant,account)};
}

test("新模拟账户如实展示零成交和等待结算，缺失字段不补零", () => {
  const {account,variant,render} = cardFixture();
  const empty = {markets:0,settled:0,correct:0,wrong:0,pending:0};
  account.crossing = {base:empty,filtered:empty,filled:empty,coverage:null,settlement_days:0,net_without_best_day:null};
  let html = render();
  assert.match(html,/初始本金 \$100\.00 · 每笔最多 \$5\.00（含费）/);
  assert.match(html,/最多同时持仓 1 笔 · 滚动 24 小时亏损额度 \$8\.00/);
  assert.match(html,/现金余额 \$100\.00 · 当前持仓 0 笔/);
  assert.match(html,/成交 0 笔/);
  assert.match(html,/成交方向命中率 待首场结算 · 正确 0 · 错误 0 · 待结算 0 场/);
  assert.match(html,/成交覆盖率 -（成交 0 \/ 原信号 0 场）/);
  assert.match(html,/等待 &lt;官方结算&gt;/);
  assert.doesNotMatch(html,/data-live-|0%/);
  delete variant.metrics;
  delete account.counts;
  delete account.crossing;
  html = render();
  assert.match(html,/现金余额 -/);
  assert.match(html,/成交 - 笔/);
  assert.match(html,/方向命中率 待读取/);
});

test("成交与过滤方向分别按市场计算，待结算不进命中分母", () => {
  const {account,variant,render} = cardFixture();
  account.counts = {FILLED:4,PARTIAL:1,CANCELED:2};
  variant.paper_execution = {crossing:{
    base:{markets:20}, filtered:{correct:3,wrong:6,pending:1},
    filled:{markets:5,settled:4,correct:3,wrong:1,pending:1},
    coverage:.25,net_without_best_day:-3.5,settlement_days:2,
  }};
  const html = render();
  assert.match(html,/成交 5 笔/);
  assert.match(html,/成交方向命中率 75% · 正确 3 · 错误 1 · 待结算 1 场/);
  assert.match(html,/过滤信号的原方向 · 正确 3 · 错误 6 · 待结算 1 场/);
  assert.match(html,/成交覆盖率 25%（成交 5 \/ 原信号 20 场）/);
  assert.match(html,/剔除最佳盈利日后的净盈亏 <span class="negative">-\$3\.50<\/span> · 共 2 个结算日/);
});

test("预算拦截与瞬时弱信号区分显示，时间固定为北京时间，保留执行错误", () => {
  const {account,variant,render,reason} = cardFixture();
  variant.last_signal = {reason:"弱信号"};
  account.crossing = {passed:{markets:36}, budget_blocked:true,loss_remaining:3.14,
    rolling_pnl:-4.86,budget_ready_at:Date.UTC(2026,11,13,16,22,1)/1000};
  assert.match(reason(),/剩 \$3\.14，不足每笔 \$5\.00.*00:22:01（北京）/);
  assert.match(render(),/通过方向筛选 36 场/);
  variant.last_error="读取异常";
  assert.match(reason(),/读取异常/);
  delete variant.last_error;
  account.crossing.budget_blocked=false;
  assert.equal(reason(),"弱信号");
  account.strategy_id=id+"_20";
  account.rules.max_daily_loss=20;
  assert.match(render(),/data-crossing-account="MAIN_OPTIMIZED_CROSSING_20"/);
  assert.match(render(),/亏损额度 \$20\.00/);
  assert.doesNotMatch(render(),/额度恢复/);
});

for (const selection of [id, id+"_20", "MAIN_OPTIMIZED_CALIBRATED"]) {
test(`从实盘视图选择 ${selection} 同步三张表，仅展示其模拟账户`, () => {
  const scope = "experiment:" + selection;
  const events = {}, tables = [];
  const status = {metrics:{cash_balance:999},runtime:{last_signal:{side:"Down"},managed_live:{enabled:true,settings:{strategies:{MAIN:{enabled:true}}}}}};
  const env = vm.createContext({accountScope:"main", latestStatus:status, window:{}, setInterval(){},
    document:{addEventListener:(type,listener)=>{events[type]=listener;}}, ids:{accountScopeSelect:{value:scope},openDataScope:{},orderDataScope:{},recentDataScope:{}},
    openDataScope:"main",orderDataScope:"main",recentDataScope:"main",handleDataScopeChange:(kind,value)=>tables.push([kind,value]),
    renderAll(){},loadEquityCurve:async()=>{},showError:assert.fail,requestAnimationFrame:fn=>fn(),fetch:assert.fail,
    hasSeparatePaperLedger:()=>false, isForecastPaperStrategy:()=>false, selectedAccountVariant:()=>null});
  appFunctions(env, ["isCrossingPaperStrategy","handleAccountScopeChange","parseAccountScope","selectedAccountMetrics","selectedAccountSignal"]);
  vm.runInContext(source("managed-live.js"), env);
  const ui = env.window.ManagedLiveUI;
  events.change({target:{id:"managed-data-view",value:"live"}});
  assert.equal(ui.active(status),true);
  env.handleAccountScopeChange();
  assert.deepEqual(tables,[["open",scope],["order",scope],["recent",scope]]);
  assert.equal(ui.active(status),false);
  assert.equal(env.selectedAccountMetrics(status).cash_balance,undefined);
  assert.equal(env.selectedAccountSignal(status).side,undefined);
  env.selectedAccountVariant=()=>({metrics:{cash_balance:97},last_signal:{side:"Up"}});
  assert.equal(env.selectedAccountMetrics(status).cash_balance,97);
  assert.equal(env.selectedAccountSignal(status).side,"Up");
});
}
