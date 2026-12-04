(() => {
  "use strict";
  const byId = key => document.getElementById("twap-" + key);
  const missing = "—";
  const valid = Number.isFinite;
  const numeric = (value, digits = 2) => valid(value)
    ? value.toLocaleString("zh-CN", { maximumFractionDigits: digits }) : missing;
  const money = value => valid(value) ? (value < 0 ? "−$" : "$") +
    Math.abs(value).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : missing;
  const cents = value => valid(value) ? numeric(value * 100, 3) + "¢" : missing;
  const percent = value => valid(value) ? numeric(value * 100) + "%" : missing;
  const gap = value => valid(value) ? (value > 0 ? "+" : "") + numeric(value * 100) + " 个百分点" : missing;
  const date = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit",
    day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" });
  const time = ms => valid(ms) && ms > 0 ? date.format(ms) : missing;
  const side = value => ({ Up: "涨", Down: "跌" })[value] || missing;
  const action = value => ({ WAIT: "等待", BUY_PENDING: "等待确认买入", SELL_PENDING: "等待确认卖出",
    BUY: "模拟买入", SELL: "提前卖出", HOLD: "继续持有", SETTLE: "官方结算" })[value] || missing;
  const lists = new Map();
  let active = false;
  const limitControl = window.PaperLimit?.mount("twap", () => active);
  const leadStrategy = "BTC_TWAP_LEAD_R2_PAPER_V1";
  let reportRequest, pollTimer, lastReportTime;
  let backtestReady = false, backtestRequest;

  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function pnl(value) {
    const text = (valid(value) && value > 0 ? "+" : "") + money(value);
    return el("strong", text, value > 0 ? "twap-gain" : value < 0 ? "twap-loss" : "");
  }
  function market(slug) {
    if (typeof slug !== "string" || !/^btc-updown-5m-\d+$/.test(slug)) return slug || missing;
    const start = Number(slug.split("-").pop());
    const link = el("a", "BTC " + time(start * 1000) + " 起");
    link.href = "https://polymarket.com/event/" + slug;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
  }
  function metrics(id, items) {
    byId(id).replaceChildren(...items.map(([label, value]) => {
      const pair = el("div"), dd = el("dd");
      dd.append(value);
      pair.append(el("dt", label), dd);
      return pair;
    }));
  }
  function table(id, headings, rows, cells, empty) {
    const key = JSON.stringify(rows);
    if (lists.get(id) === key) return;
    lists.set(id, key);
    const host = byId(id);
    if (!rows.length) {
      host.replaceChildren(el("p", empty, "twap-empty"));
      return;
    }
    const result = el("table"), header = result.createTHead().insertRow();
    for (const label of headings) {
      const th = el("th", label);
      th.scope = "col";
      header.append(th);
    }
    const body = result.createTBody();
    for (const row of rows) {
      const tr = body.insertRow();
      cells(row).forEach((value, i) => {
        const td = tr.insertCell();
        if (headings[i] === "原因") td.className = "twap-reason";
        td.append(value);
      });
    }
    host.replaceChildren(result);
  }

  function renderLead(d) {
    const a = d.account, m = d.model || {}, h = d.health || {}, lead = d.lead_health || {}, now = Date.now();
    const stamp = h.heartbeat_ms || d.as_of * 1000;
    const recent = valid(stamp) && now - stamp <= 30000 && now - stamp >= -2000;
    const limitReady = valid(d.rules.max_per_round);
    const ready = recent && limitReady && d.stale !== true && h.market_ok !== false && h.books_ok !== false && h.model_ok !== false && lead.ok !== false && m.lead_observed !== false;
    const status = byId("lead-health");
    status.dataset.ok = String(ready);
    status.textContent = !recent ? "候选账户心跳待确认" : !limitReady ? "开仓额度待读取" : ready ? "运行中 · 前向模拟" : "正在等待有效行情";
    const participation = d.participation;
    const rate = participation?.observed_closed > 0
      ? percent(participation.entered_closed / participation.observed_closed) + "（" +
        numeric(participation.entered_closed) + " / " + numeric(participation.observed_closed) + " 场）"
      : missing;
    metrics("lead-account", [
      ["起始模拟资金", money(a.initial)], ["账户净值", money(a.equity)], ["可用现金", money(a.cash)],
      ["持仓成本", money(a.basis)], ["已实现盈亏", pnl(a.realized)], ["持仓浮动盈亏", pnl(a.unrealized)],
      ["累计手续费", valid(a.fees) ? "$" + numeric(a.fees, 4) : missing], ["模拟买入", numeric(a.entries)],
      ["提前卖出 / 官方结算", numeric(a.early_exits) + " / " + numeric(a.settlements)],
      ["前向开仓率（已结束市场）", rate],
    ]);
    const contract = d.market || {}, r = d.rules;
    byId("market").replaceChildren("当前市场　", market(contract.slug), "　截止 ", time(contract.end * 1000), "（北京）");
    metrics("model", [
      ["开盘目标价 K", money(m.target_price)], ["BTC 现价 S", money(m.spot)],
      ["分钟波动 σ（美元）", money(m.sigma_dollar_min)], ["剩余时间 τ（分钟）", numeric(m.tau_minutes, 3)],
      ["末 60 秒已观察时长", valid(m.known_seconds) ? numeric(m.known_seconds, 1) + " 秒" : missing],
      ["已观察均价 A", money(m.observed_average)], ["Chainlink 预计结算均价 M", money(m.projected_final_twap)],
      ["L1 涨概率", percent(m.p_up)], ["L1 跌概率", percent(m.p_down)],
    ]);
    const rows = ["Up","Down"].map(direction => ({ direction, ...(d.quotes?.[direction] || {}) }));
    table("quotes", ["方向", "买一", "卖一", "费率", "盘口时间（北京）"], rows,
      row => [side(row.direction), cents(row.bid), cents(row.ask), percent(row.fee_rate), time(row.source_ms)],
      "等待双边报价。");
    byId("rules").textContent = (valid(r.max_per_round) ? "当前执行的含费上限 " + money(r.max_per_round) : "开仓额度待读取") + " · 买入优势门槛 " + gap(r.entry_edge) +
      " · 提前卖出优势门槛 " + gap(r.exit_edge) + " · 确认间隔 " + numeric(r.confirm_ms / 1000, 2) + " 秒";
    table("positions", ["市场（北京）", "方向", "持仓份额", "含费成本", "估值买一", "盘口时间（北京）", "浮动盈亏"],
      d.positions, row => [market(row.slug), side(row.side), numeric(row.shares, 4), money(row.basis),
        cents(row.bid), time(row.mark_ms), pnl(row.unrealized)], "模拟账户目前空仓。");
    table("decisions", ["判断时间（北京）", "市场（北京）", "动作", "方向", "当时涨概率", "含费可成交价", "优势", "原因"],
      d.decisions, row => [time(row.at_ms), market(row.slug), action(row.action), side(row.side), percent(row.p_up),
        cents(row.price), gap(row.edge), row.reason || missing], "尚无判断记录。");
    const latest = d.decisions[0];
    const display = byId("lead-decision");
    if (latest) {
      display.replaceChildren("最近判断 " + time(latest.at_ms) + "（北京） · ", market(latest.slug), " · " +
        [action(latest.action), latest.side && side(latest.side), latest.reason].filter(Boolean).join(" · "));
    } else {
      display.textContent = "等待首轮前向判断。";
    }
    const quote = latest?.slug === d.market?.slug ? d.quotes?.[latest?.side] : null;
    const evidence = [];
    if (valid(latest?.price)) evidence.push("判断时含费可成交价 " + cents(latest.price));
    if (valid(latest?.edge)) evidence.push("判断时优势 " + gap(latest.edge));
    if (quote) evidence.push(side(latest.side) + "侧最新买一 / 卖一 " + cents(quote.bid) + " / " + cents(quote.ask) +
      "（" + time(quote.source_ms) + " 北京）");
    byId("lead-evidence").textContent = evidence.join(" · ");
    const inputs = ["后台心跳 " + time(stamp)];
    if (valid(m.chainlink_p_up)) inputs.push("Chainlink 涨概率 " + percent(m.chainlink_p_up));
    if (valid(m.p_up)) inputs.push("L1 涨概率 " + percent(m.p_up));
    if (valid(m.lead_delta_dollars)) inputs.push("币安短时变动 " + (m.lead_delta_dollars > 0 ? "+" : "") + money(m.lead_delta_dollars));
    if (valid(m.lead_source_ms)) inputs.push("币安收盘 " + time(m.lead_source_ms));
    if (valid(m.lead_received_ms)) inputs.push("币安行情收到 " + time(m.lead_received_ms));
    inputs.push(m.reason, typeof lead.reason === "string" ? lead.reason : "", ...(Array.isArray(h.errors) ? h.errors : []));
    byId("lead-inputs").textContent = inputs.filter(Boolean).join(" · ");
    table("lead-trades", ["时间（北京）", "BTC 市场", "动作", "方向", "份额", "成交 / 兑付价", "手续费", "扣费盈亏"],
      d.trades, row => [time(row.at_ms), market(row.slug), action(row.action), side(row.side), numeric(row.shares, 4),
        cents(row.price), valid(row.fee) ? "$" + numeric(row.fee, 4) : missing, pnl(row.pnl)], "尚无前向成交。");
  }

  async function poll() {
    if (!active || document.hidden || reportRequest) return;
    limitControl?.refresh();
    const current = new AbortController();
    reportRequest = current;
    const timeout = setTimeout(() => current.abort(), 5000);
    try {
      const response = await fetch("/api/twap-r2", { cache: "no-store", signal: current.signal });
      if (!response.ok) throw Error();
      const data = await response.json();
      if (data.strategy_id !== leadStrategy || data.mode !== "PAPER_ONLY" || !data.account ||
          !data.rules || ![data.decisions, data.trades, data.positions].every(Array.isArray)) throw Error();
      if (reportRequest !== current) return;
      renderLead(data);
      lastReportTime = data.as_of * 1000;
    } catch {
      if (reportRequest !== current) return;
      const status = byId("lead-health");
      status.textContent = lastReportTime ? "读取中断 · 显示上次记录" : "暂时连不上 L1 模拟盘";
      status.dataset.ok = "false";
      const note = lastReportTime ? "上次读取 " + time(lastReportTime) + "（北京）" : "正在重试。";
      byId("lead-inputs").textContent = note;
    } finally {
      clearTimeout(timeout);
      if (reportRequest === current) {
        reportRequest = null;
        if (active && !document.hidden) pollTimer = setTimeout(poll, 2000);
      }
    }
  }

  async function readBacktest() {
    if (!active || document.hidden || backtestReady || backtestRequest) return;
    const current = new AbortController();
    backtestRequest = current;
    const timeout = setTimeout(() => current.abort(), 5000);
    const retry = byId("backtest-retry");
    retry.hidden = true;
    try {
      const response = await fetch("/static/twap-backtest.json", { cache: "no-cache", signal: current.signal });
      if (!response.ok) throw Error();
      const data = await response.json();
      if (data.strategy_id !== leadStrategy || !Array.isArray(data.rows) || !data.rows.length ||
          !data.rows.every(row => typeof row.period === "string" && typeof row.scenario === "string" &&
            valid(row.entries) && valid(row.realized))) throw Error();
      if (current !== backtestRequest) return;
      table("lead-windows", ["时间窗口", "成交情景", "模拟买入", "提前卖出", "官方结算", "扣费净盈亏", "手续费", "已实现最大回撤"],
        data.rows, row => [row.period, row.scenario, numeric(row.entries), numeric(row.early_exits), numeric(row.settled),
          pnl(row.realized), money(row.fees), money(row.max_realized_drawdown)], "暂无 L1 历史回测。");
      byId("lead-history-note").textContent = typeof data.note === "string" ? data.note : "";
      backtestReady = true;
    } catch {
      if (current !== backtestRequest) return;
      byId("lead-history-note").textContent = "暂未取得 L1 历史回测结果。";
      retry.hidden = false;
    } finally {
      clearTimeout(timeout);
      if (current === backtestRequest) backtestRequest = null;
    }
  }
  byId("backtest-retry").addEventListener("click", readBacktest);
  function sync() {
    clearTimeout(pollTimer);
    if (active && !document.hidden) {
      poll();
      readBacktest();
    } else {
      limitControl?.hide();
      reportRequest?.abort();
      reportRequest = null;
      backtestRequest?.abort();
      backtestRequest = null;
    }
  }
  window.TwapPaper = { setVisible(visible) {
    if (active === visible) return;
    active = visible;
    sync();
  } };
  document.addEventListener("visibilitychange", sync);
})();
