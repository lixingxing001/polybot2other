(() => {
  const byId = id => document.getElementById("tail-live-" + id);
  const form = byId("form");
  if (!form) return;
  const mode = byId("mode"), budget = byId("budget"), toggle = byId("toggle"), save = byId("save");
  const exits = {hold:"持有到官方结算", recover:"翻倍先收回本金"};
  const states = {PREPARED:"已记录待提交", SUBMITTING:"提交中", UNKNOWN:"等待核对", PENDING:"已提交，等待官方结果",
    QUARANTINED:"单独核对中", FILLED:"成交已核对", CANCELED:"已撤回或到期", REJECTED:"交易所拒单",
    OPEN:"持仓中", CLOSED:"已平仓", REDEEMABLE:"已结算待领取", SETTLED:"已结算"};
  let state, token, visible = false, dirty = false, busy = false, fetching = false, online = false, timer;
  const cash = n => Number.isFinite(n) ? "$" + n.toFixed(2) : "待核对";
  const date = ts => new Date(ts * 1000).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false});
  function paragraph(parent, value) {
    const p = document.createElement("p"); p.textContent = value; parent.append(p);
  }
  function render() {
    const s = state?.settings;
    const ready = online && !!s && !busy;
    mode.disabled = budget.disabled = !ready;
    save.disabled = !ready || !dirty;
    toggle.disabled = !ready || (!s.enabled && (!state.master || !!state.blocked));
    if (!s || !online) {
      byId("status").textContent = "连接状态待确认";
      byId("wallet").textContent = "正在重新读取实盘开关和钱包状态";
      byId("note").textContent = "";
      return;
    }
    if (!dirty) { mode.value = s.mode; budget.value = s.budget; }
    toggle.textContent = s.enabled ? "关闭实盘新开仓" : "开启实盘新开仓";
    const short = Number.isFinite(state.capacity) && state.capacity < s.budget;
    byId("status").textContent = !s.enabled ? "实盘新开仓已关闭" : !state.master ? "共享实盘总开关已关闭" :
      state.blocked ? "已开启，等待钱包就绪" : short ? "已开启，等待可用资金" : "实盘新开仓已开启";
    const wallet = byId("wallet");
    wallet.textContent = "真实钱包余额 " + cash(state.balance) + " · 本策略挂单及持仓成本 " + cash(state.exposure) +
      " / " + cash(state.cap) + " · 共享实盘总开关" + (state.master ? "已开" : "已关") + " ";
    if (!state.master) {
      const link = document.createElement("a"); link.href = "#bot"; link.textContent = "去 BTC 页查看总开关"; wallet.append(link);
    }
    byId("note").textContent = [short ? "当前可用下单额度 " + cash(state.capacity) + "，低于每期设置 " + cash(s.budget) : "",
      state.blocked, short && state.message === "已准备，等待本期正式判断" ? "" : state.message,
      state.heartbeat ? "后台最近检查 " + date(state.heartbeat) : "等待后台首次检查",
      "下次正式判断 " + date(state.next_cut) + "（北京时间）"].filter(Boolean).join(" · ");
    const history = byId("history"); history.replaceChildren();
    if (!state.days.length) paragraph(history, "暂无实盘正式判断记录。");
    for (const d of state.days) {
      paragraph(history, d.day + " · " + exits[d.mode] + " · " + (d.state ? (states[d.state] || d.state) : "跳过") +
        " · " + d.reason + (d.state ? " · 已成交 " + d.confirmed_shares + " 份，成交本金 " + cash(d.confirmed_notional) : "") +
        (d.error ? " · " + d.error : ""));
    }
    if (!state.positions.length) paragraph(history, "暂无实盘持仓记录。");
    for (const p of state.positions) paragraph(history, p.round_id + " · " + (states[p.status] || p.status) + " · " +
      exits[p.mode] + " · 剩余 " + p.remaining_shares + " 份 · 买入成本 " + cash(p.total_cost) +
      " · 卖出净回款 " + cash(p.recovered) + " · 结算可领 " + cash(p.claim_due) + " · 已实现盈亏 " + cash(p.realized_pnl));
  }
  async function load() {
    if (!visible || document.hidden || busy || fetching) return;
    fetching = true;
    try {
      const r = await fetch("/api/tail-r1/live",{cache:"no-store",signal:AbortSignal.timeout(6500)});
      if (!r.ok) throw Error();
      const data = await r.json();
      if (data.strategy !== "TAIL_R1_DAILY_LIVE" || !data.settings || !data.control_token) throw Error();
      if (!busy && (!state || data.settings.revision >= state.settings.revision)) {
        if (dirty && state && data.settings.revision !== state.settings.revision) {
          dirty = false; feedback("其他窗口已更改设置，请核对最新值。");
        }
        state = data; token = data.control_token; online = true;
      }
    } catch { if (!busy) online = false; }
    finally { fetching = false; render(); }
  }
  function feedback(message) {
    byId("feedback").textContent = message;
  }
  async function change(enabled, switching) {
    if (busy || !online || !state || !token) return;
    const turningOff = switching && !enabled;
    if (!turningOff && !form.reportValidity()) return;
    const choice = turningOff ? state.settings.mode : mode.value;
    const amount = turningOff ? state.settings.budget : Number(budget.value);
    if (enabled && !window.confirm((switching ? "开启 TAIL-R1 实盘新开仓？" : "更新正在运行的实盘设置？") +
      "\n每期最多 " + cash(amount) + "，" + exits[choice] + "。将使用真实钱包。")) return;
    busy = true; render();
    try {
      const r = await fetch("/api/tail-r1/live/settings",{method:"POST",cache:"no-store",
        headers:{"Content-Type":"application/json","X-Live-Control":token},signal:AbortSignal.timeout(10000),
        body:JSON.stringify({enabled,budget:amount,mode:choice,revision:state.settings.revision})});
      const body = await r.json();
      if (!r.ok || body.strategy !== "TAIL_R1_DAILY_LIVE") throw Error(body.error || "请重新读取开关状态");
      state = body; dirty = false;
      feedback(turningOff ? "已关闭实盘新开仓。已有挂单将核对撤回结果。" : enabled ? "已保存，实盘按正式判断执行。" : "已保存。实盘新开仓已关闭。");
    } catch (e) { feedback(e.message || "请重新读取实盘状态"); }
    finally { busy = false; online = false; render(); await load(); }
  }
  form.addEventListener("input",() => { dirty = true; feedback(""); render(); });
  form.addEventListener("submit",e => { e.preventDefault(); if (state) change(state.settings.enabled, false); });
  toggle.addEventListener("click",() => { if (state) change(!state.settings.enabled, true); });
  window.TailLive = {setVisible(value) {
    clearInterval(timer); visible = value;
    if (visible) { feedback(""); load(); timer = setInterval(load, 7000); }
  }};
  document.addEventListener("visibilitychange",load);
})();
