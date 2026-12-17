const {test} = require("node:test");
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const code = readFileSync(path.join(__dirname, "../src/polybot2other/static/app.js"), "utf8");
const ui = vm.createContext({money: new Intl.NumberFormat("en-US", {style:"currency", currency:"USD"}),
  cls: n => n < 0 ? "negative" : "positive"});
for (const name of ["calibratedPaperCard", "toNumber", "fmtPctCell", "fmtMoneyCell", "fmtSignedMoneyCell", "fmtNumberCell", "safe"]) {
  const match = code.match(new RegExp("^function " + name + "\\([\\s\\S]*?^}", "m"));
  assert.ok(match, name);
  vm.runInContext(match[0], ui);
}
function card(overrides = {}) {
  return ui.calibratedPaperCard({
    name:"主账户（优化版）· 概率校准候选", strategy_id:"MAIN_OPTIMIZED_CALIBRATED",
    rules:{stake_dollars:5, max_open_trades:1, max_daily_loss:8},
    last_event:{message:"等待 <原始信号>"},
    calibration:{observed:12, training:8, min_training:60, validation:0, min_validation:30,
      marks:[{seconds:10, samples:0, clv:null}], ...overrides},
  }, {metrics:{initial_balance:100, cash_balance:95, realized_pnl:0}});
}

test("训练中显示验证条件和真实空值，禁止实盘操作", () => {
  const html = card();
  assert.match(html, /训练组已结 8 场（至少 60）/);
  assert.match(html, /10 秒 待采样（0 笔）/);
  assert.match(html, /data-crossing-account="MAIN_OPTIMIZED_CALIBRATED"/);
  assert.match(html, /每笔含费最多 \$5\.00/);
  assert.doesNotMatch(html, /data-live|<原始信号>|NaN|undefined|优于两项基准/);
});

test("验证集同向对比、原始零分和负 CLV 如实展示", () => {
  const stats = {validation:31, training:80, brier:0, base_brier:.13, market_brier:.12, hit_rate:1,
    mean_probability:.9, validation_fills:2, validation_net:-1.22,
    latest:{side:"Down", score:.85, probability:.74, midpoint:.72},
    marks:[{seconds:10, samples:7, clv:.01},{seconds:30, samples:6, clv:0},{seconds:60, samples:3, clv:-.012}]};
  const html = card(stats);
  assert.match(html, /校准误差低于两项基准/);
  assert.match(html, /校准 0 · 原始 0.13 · 盘口 0.12/);
  assert.match(html, /看跌 · 原分数 85% · 校准 74% · 盘口 72%/);
  assert.match(html, /10 秒 \+1¢（7 笔） · 30 秒 0¢（6 笔） · 60 秒 -1.2¢（3 笔）/);
  assert.match(card({...stats, brier:.12}), /尚未同时优于两项基准/);
  assert.match(card({...stats, validation:29}), /验证样本积累中/);
});
