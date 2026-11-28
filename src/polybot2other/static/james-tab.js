(() => {
  const byId = id => document.getElementById("james-" + id);
  const beijing = new Intl.DateTimeFormat("zh-CN", {timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"});
  const time = ms => Number.isFinite(ms) && ms > 0 ? beijing.format(ms) : "—";
  const number = (value, digits = 2) => Number.isFinite(value)
    ? value.toLocaleString("zh-CN", {maximumFractionDigits: digits}) : "—";
  const price = value => Number.isFinite(value) ? number(100 * value, 4) + "¢" : "—";
  const money = (value, signed = false, digits = 2) => Number.isFinite(value)
    ? (value < 0 ? "−$" : signed && value > 0 ? "+$" : "$") + Math.abs(value).toLocaleString("zh-CN",
      {minimumFractionDigits: digits, maximumFractionDigits: digits}) : "—";
  const tables = new Map();
  let active = false, request = null, next = null, lastData = null;

  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function pnl(value) {
    return el("strong", money(value, true), value > 0 ? "james-gain" : value < 0 ? "james-loss" : "");
  }
  function duration(s) {
    if (!Number.isFinite(s) || s < 0) return "—";
    if (s < 60) return number(s, 1) + " 秒";
    if (s < 3600) return number(s / 60, 1) + " 分钟";
    if (s < 86400) return number(s / 3600, 1) + " 小时";
    return number(s / 86400, 1) + " 天";
  }
  function metric(name, value) {
    const item = el("div"), valueNode = el("dd");
    valueNode.append(value);
    item.append(el("dt", name), valueNode);
    return item;
  }
  function market(row) {
    const title = row.title || row.slug || "市场待确认";
    const event = row.event_slug || row.event;
    if (typeof event !== "string" || !/^[a-z0-9-]+$/.test(event)) return el("span", title, "james-market");
    const a = el("a", title, "james-market");
    a.href = "https://polymarket.com/event/" + event;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    return a;
  }
  function table(id, labels, rows, cells, empty) {
    const target = byId(id);
    const key = JSON.stringify(rows.length ? rows : empty);
    if (tables.get(id) === key) return;
    if (!rows.length) {
      target.replaceChildren(el("p", empty, "james-note"));
      target.removeAttribute("tabindex");
    } else {
      const table = el("table"), heading = table.createTHead().insertRow();
      for (const name of labels) {
        const th = el("th", name);
        th.scope = "col";
        heading.append(th);
      }
      const body = table.createTBody();
      for (const row of rows) {
        const tr = body.insertRow();
        for (const cell of cells(row)) tr.insertCell().append(cell);
      }
      target.tabIndex = 0;
      target.replaceChildren(table);
    }
    tables.set(id, key);
  }

  const probability = value => Number.isFinite(value) ? number(value * 100) + "%" : "—";
  const advantage = value => Number.isFinite(value)
    ? (value > 0 ? "+" : "") + number(100 * value) + " 个百分点" : "—";
  const decision = code => ({BUY: "模拟买入", SKIP: "跳过"}[code] || "待判断");
  const categories = {politics: "政治", sports: "体育", crypto: "加密资产", business: "商业", finance: "金融",
    economics: "经济", weather: "天气", science: "科学", culture: "文化", technology: "科技", entertainment: "娱乐"};

  function health(data, disconnected) {
    const h = data?.health || {}, status = byId("status");
    const ttl = Math.max(15000, (h.poll_seconds || 5) * 3000);
    const age = Date.now() - h.heartbeat_ms;
    const fresh = Number.isFinite(h.heartbeat_ms) && age >= 0 && age <= ttl;
    const ready = h.ok === true && fresh;
    status.dataset.ok = String(!disconnected && ready);
    if (disconnected) status.textContent = data ? "读取中断 · 显示上次记录" : "暂时连不上模拟服务 · 正在重试";
    else if (!h.heartbeat_ms) status.textContent = "等待首次后台心跳";
    else if (!fresh) status.textContent = "后台心跳已延迟";
    else if (!h.scan_ms && h.in_progress?.discover) status.textContent = "后台有心跳 · 正在发现市场";
    else if (!ready) status.textContent = "后台有心跳 · 部分数据待更新";
    else status.textContent = h.sample_count ? "运行中 · 正在筛选事件" : "运行中 · 等待历史样本";
    if (!data) {
      byId("observation").textContent = "尚未取得自主判断记录。";
      byId("window").textContent = "尚未取得当前市场的入场判断。";
      byId("window-time").textContent = "";
      for (const id of ["recent", "positions", "fills", "settlements"]) {
        byId(id).replaceChildren(el("p", "暂时无法读取记录。", "james-note"));
      }
      return;
    }
    byId("health").replaceChildren(metric("最近后台心跳（北京）", time(h.heartbeat_ms)),
      metric("最近发现市场（北京）", time(h.discovery_ms)), metric("最近扫描行情（北京）", time(h.scan_ms)),
      metric("历史样本更新（北京）", time(h.history_ms)), metric("最近检查结算（北京）", time(h.settlement_ms)),
      metric("监测市场 / 历史校准记录", number(h.market_count) + " / " + number(h.sample_count)),
      metric("可用双边报价 / 已检查结果", number(h.quoted_outcomes) + " / " + number(h.checked_outcomes)));
    if (data.price_benchmark) byId("health").append(metric("严格组 / 高价基准模拟买入",
      number(data.counts?.buys) + " 笔 / " + number(data.price_benchmark.fills) + " 笔 · 基准待确认 " + number(data.price_benchmark.pending) + " 笔"));
    const focus = h.history_focus;
    if (focus?.category) byId("health").append(metric("历史采集优先类别", focus.category + " · " + number(focus.cohorts) + " 个待补样本组"));
    const validation = data.forward_validation;
    if (validation) {
      byId("health").append(metric("前向概率验证（独立事件）",
        "事前记录 " + number(validation.recorded) + " · 已评分 " + number(validation.scored)
        + (validation.void ? " · 无效结算 " + number(validation.void) : "")));
      if (validation.scored) byId("health").append(metric("概率误差 Brier（越低越好）",
        "模型 " + number(validation.model_brier, 4) + " · 同期盘口中点 " + number(validation.market_brier, 4)));
    }
    const taskNames = {discover: "发现市场", history: "更新历史", book: "读取盘口", mark: "更新持仓估值", benchmark: "确认基准盘口", settle: "检查结算"};
    const running = Object.entries(h.in_progress || {}).filter(([id, n]) => taskNames[id] && n > 0);
    if (running.length) byId("health").append(metric("正在处理", running.map(([id, n]) => taskNames[id] + " × " + number(n)).join(" · ")));
    const error = byId("errors");
    error.hidden = !h.errors?.length;
    error.textContent = (h.errors || []).join(" · ");
  }

  function decisionWindow(summary) {
    const node = byId("window"), stamp = byId("window-time");
    if (!summary) {
      stamp.textContent = "";
      node.textContent = "等待后台更新当前市场的统计。";
      return;
    }
    stamp.textContent = "截至 " + time(summary.as_of_ms) + "（北京）";
    const checked = summary.checked_outcomes, groups = summary.groups;
    if (!checked) {
      node.textContent = summary.active_outcomes
        ? "最近 " + number(summary.window_seconds) + " 秒尚无当前市场的判断，等待读取盘口。"
        : "等待发现可交易的事件市场。";
      return;
    }
    const metrics = el("dl", null, "james-metrics");
    metrics.append(metric("价格或期限超出范围", number(groups.out_of_scope)),
      metric("同类历史样本不足", number(groups.sample_short)),
      metric("样本充足，可比较成本", number(groups.ready)),
      metric("盘口、额度等其他原因", number(groups.other)));
    const intro = "最近 " + number(summary.window_seconds) + " 秒内已判断 " + number(summary.checked_markets) + " 个合约，"
      + "覆盖当前 " + number(summary.active_outcomes) + " 个结果中的 " + number(checked) + " 个。每个结果只计最新一次。";
    const row = summary.best;
    if (!row) {
      node.replaceChildren(el("p", intro, "james-call"), metrics,
        el("p", "本窗口还没有同时具备足够历史样本和可成交报价的结果。", "james-call"));
      return;
    }
    const best = el("p", null, "james-call");
    best.append(el("strong", "样本充足的结果中，扣费后优势最高"), " · ", market(row),
      " · " + row.side + " · " + time(row.at) + "（北京）");
    const gap = summary.threshold - row.edge;
    let distance = "已超过门槛";
    if (gap > 0) distance = "距门槛还差 " + number(gap * 100, 4) + " 个百分点";
    if (gap === 0) distance = "优势恰好等于门槛，须超过才可买入";
    const comparison = "同类 " + number(row.n) + " 个事件中胜出 " + number(row.wins)
      + " 个，覆盖 " + number(row.weeks) + " 周。保守胜率 " + probability(row.p_lower)
      + "，含费买价 " + price(row.effective_price) + "，优势 " + advantage(row.edge)
      + "（门槛 " + advantage(summary.threshold) + "）。" + distance + "。";
    node.replaceChildren(el("p", intro, "james-call"), metrics, best, el("p", comparison, "james-call"));
  }

  function latest(data) {
    const node = byId("observation"), row = data.recent[0], c = data.counts || {};
    byId("counts").textContent = "严格组买入 " + number(c.buys) + " 笔"
      + (data.price_benchmark ? " · 高价基准买入 " + number(data.price_benchmark.fills) + " 笔，待确认 " + number(data.price_benchmark.pending) + " 笔" : "")
      + " · 严格组累计判断 " + number(c.decisions) + " 次，跳过 " + number(c.skips) + " 次";
    node.classList.toggle("james-skipped", row?.decision === "SKIP");
    if (!row) {
      node.textContent = "尚无正式判断。市场和历史样本的采集进度见上方。";
      return;
    }
    const note = el("p", null, "james-call");
    note.append(el("strong", decision(row.decision)), " · ", market(row), " · " + (row.side || "方向待定")
      + " · " + time(row.at) + "（北京）");
    const evidence = el("dl", null, "james-metrics");
    evidence.append(metric("同类历史样本", number(row.n)), metric("其中胜出", number(row.wins)), metric("覆盖 UTC 自然周", number(row.weeks)),
      metric("保守概率下限", probability(row.p_lower)), metric("含费可成交价", price(row.effective_price)),
      metric("扣除成本后的优势", advantage(row.edge)));
    node.replaceChildren(note, el("p", row.reason || "等待决策依据。", "james-call"), evidence);
  }

  function benchmark(b, strictFills) {
    const card = el("section", null, "panel james-account"), metrics = el("dl", null, "james-metrics");
    const confirmation = Number.isFinite(b.confirmation_retry_seconds)
      ? "至少 1 秒后取价。遇到旧报价或读取中断，间隔至少 " + number(b.confirmation_retry_seconds)
        + " 秒再查。30 秒内第一份时间有效的盘口按原限价和预算决定是否成交。"
      : "至少 1 秒后重新读取卖盘，30 秒内只确认一次。";
    card.append(el("h3", "高价基准 · 独立 $100 模拟账户"),
      el("p", "首次发现卖价 80¢ 至不足 97¢、七天内截止的事件时，记录方向和限价。" + confirmation + "成交后持有至官方结算。", "james-rule"),
      el("p", "目标每笔 $2，若低于市场最低份额则按最低份额，含费最多 $10。同一父事件只尝试一次，每类最多占用 $20，总计最多 $80，至少预留 $20。", "james-rule"));
    const fields = [["严格组模拟买入", number(strictFills)], ["基准模拟买入", number(b.fills)],
      ["已实现净盈亏", pnl(b.realized)], ["全部持仓浮动盈亏", pnl(b.unrealized)], ["账户净值", money(b.nav)],
      ["扣除待确认预留后的现金", money(b.available)], ["等待确认预留", money(b.reserve)], ["未平仓含费成本", money(b.cost)],
      ["已结算", number(b.settled)], ["待盘口确认", number(b.pending)]];
    if (Number.isFinite(b.risk_room)) fields.push(["全账户剩余开仓额度", money(b.risk_room)],
      ["因额度不足未发单", number(b.budget_skips)], ["进入确认后未成交", number(b.execution_misses)]);
    else fields.push(["累计错过", number(b.missed)]);
    for (const [label, value] of fields) metrics.append(metric(label, value));
    card.append(metrics);
    if (Number.isFinite(b.risk_room) && b.risk_room < 1) {
      card.append(el("p", "剩余额度 " + money(b.risk_room) + "，低于单笔最低成交额 $1。持仓结算或待确认额度释放后，新事件可再参与。", "james-warn"));
    }
    if (Number.isFinite(b.marked_open) && b.marked_open < b.open) {
      const note = el("p", null, "james-call");
      note.append("当前有 " + number(b.marked_open) + " / " + number(b.open) + " 笔持仓有足量买盘");
      if (b.marked_open > 0) note.append("，这些持仓的含费卖出估值为 " + money(b.marked_value)
        + "，浮动盈亏 ", pnl(b.marked_value - b.marked_cost));
      note.append("。其余 " + number(b.open - b.marked_open) + " 笔待报价，整组净值待定。");
      card.append(note);
    }
    const first = el("p", null, "james-call");
    if (b.first_fill) {
      const f = b.first_fill;
      first.append(el("strong", "首笔模拟成交"), " · ", market(f), " · " + f.side + " · " + time(f.at)
        + "（北京） · " + number(f.qty) + " 份 × " + price(f.price) + " · 含费 " + money(f.cost));
    } else first.textContent = "自 " + time(b.start_ms) + "（北京）起，等待首笔通过盘口确认的模拟成交。";
    card.append(first);
    if (b.open_positions?.length) {
      const wrap = el("div", null, "james-scroll"), t = el("table"), head = t.createTHead().insertRow();
      for (const label of ["持仓市场 / 方向", "买入时间（北京）", "份额", "含费成本", "按买盘卖出估值", "浮动盈亏"])
        head.append(el("th", label));
      const body = t.createTBody();
      for (const pos of b.open_positions) {
        const tr = body.insertRow();
        tr.insertCell().append(market(pos), " · " + pos.side);
        for (const value of [time(pos.at), number(pos.shares), money(pos.cost), Number.isFinite(pos.value)
          ? money(pos.value) : "待足量报价", pnl(pos.unrealized)]) tr.insertCell().append(value);
      }
      wrap.append(t);
      card.append(el("h4", "当前基准持仓（" + number(b.open) + " 笔）"), wrap);
    }
    if (b.recent.length) {
      const states = {PENDING:"确认中",MISSED:"错过",OPEN:"已买入",SETTLED:"已结算"};
      const wrap = el("div", null, "james-scroll"), t = el("table"), head = t.createTHead().insertRow();
      for (const label of ["首次观察（北京）", "市场 / 方向", "状态", "依据", "原限价", "含费成本", "结算盈亏"]) head.append(el("th",label));
      const body = t.createTBody();
      for (const r of b.recent) {
        const tr = body.insertRow(); tr.insertCell().append(time(r.at)); tr.insertCell().append(market(r), " · " + r.side);
        const status = r.capacity_blocked ? "额度不足 · 未发单" : states[r.state];
        for (const value of [status,r.reason,price(r.limit),r.shares ? money(r.cost) : "—",pnl(r.pnl)]) tr.insertCell().append(value);
      }
      wrap.append(t);card.append(el("h4", "最近入场判断"), wrap);
    }
    return card;
  }

  function account(data) {
    const node = byId("accounts"), a = data.accounts.find(item => item.id === "event");
    if (!a) { node.replaceChildren(el("p", "等待独立模拟账本。", "james-note")); return; }
    const card = el("section", null, "panel james-account"), profits = el("dl", null, "james-profit");
    profits.append(metric("已实现净盈亏", pnl(a.realized)), metric("持仓浮动盈亏", pnl(a.unrealized)));
    const metrics = el("dl", null, "james-metrics");
    const rows = [
      ["账户净值", money(a.nav)], ["可用现金", money(a.cash)], ["未平含费成本", money(a.open_cost)],
      ["累计手续费", money(a.fees, false, 4)], ["累计模拟买入", number(a.fills)],
      ["当前持仓", number(a.open_positions)], ["已结算", number(a.settled)],
      ["按逐场结算计算的最大回撤", a.settled === 0 ? "暂无样本" : money(a.settled_drawdown)],
    ];
    for (const [label, value] of rows) metrics.append(metric(label, value));
    card.append(el("h3", "严格组 · 事件模拟账户"), el("p", "起始 $100 · 每笔最多 $10 · 同一事件未平成本最多 $20 · 总未平成本最多 $80", "james-rule"), profits, metrics);
    if (a.open_positions > a.marked_positions) {
      card.append(el("p", (a.open_positions - a.marked_positions) + " 项持仓缺少足以卖出全仓的新鲜买盘，估值待更新。", "james-warn"));
    }
    node.replaceChildren(card);
    if (data.price_benchmark) node.append(benchmark(data.price_benchmark, a.fills));
  }

  function render(d) {
    health(d, false);
    decisionWindow(d.decision_window);
    latest(d);
    account(d);
    table("recent", ["判断时间（北京）", "市场", "方向", "决定", "原因", "类别", "历史价格档", "历史期限档", "样本 / 胜出", "覆盖 UTC 周数",
      "估计胜率", "概率下限", "卖一", "含费可成交价", "优势", "盘口时间（北京）"], d.recent,
      r => [time(r.at), market(r), r.side || "—", decision(r.decision), el("span", r.reason || "—", r.decision === "SKIP" ? "james-reason james-warn" : "james-reason"),
        categories[r.category] || r.category || "—", r.price_band || "—", r.horizon_band || "—", number(r.n) + " / " + number(r.wins), number(r.weeks),
        probability(r.p_estimate), probability(r.p_lower), price(r.ask), price(r.effective_price), advantage(r.edge), time(r.source_ms)],
      "暂无自主判断记录。");
    table("positions", ["市场", "方向", "建仓时间（北京）", "到期时间（北京）", "买入均价", "份额", "含费成本", "买一", "买价时间（北京）", "持仓估值", "浮动盈亏"],
      d.positions, r => [market(r), r.side || "—", time(r.opened_ms), time(r.end * 1000), price(r.entry_price),
        number(r.shares), money(r.cost), price(r.bid), time(r.mark_ms), money(r.value), pnl(r.unrealized)], "独立模拟账户目前没有持仓。");
    table("fills", ["买入时间（北京）", "市场", "方向", "含费可成交价", "份额", "实际支出（含费）", "手续费", "当时优势"],
      d.fills || [], r => [time(r.at), market(r), r.side || "—", price(r.effective_price), number(r.shares), money(r.cost),
        money(r.fee, false, 4), advantage(r.edge)], "尚无模拟买入。");
    table("settlements", ["结算时间（北京）", "市场", "方向", "持有时长", "份额", "含费成本", "兑付", "净盈亏"],
      d.settlements || [], r => [time(r.closed_ms), market(r), r.side || "—", duration((r.closed_ms - r.opened_ms) / 1000),
        number(r.shares), money(r.cost), money(r.payout), pnl(r.net_pnl)], "尚无已取得官方结果的模拟持仓。");
  }

  async function poll() {
    if (!active || document.hidden || request) return;
    const current = new AbortController();
    request = current;
    const timeout = setTimeout(() => current.abort(), 4500);
    try {
      const response = await fetch("/api/james-paper", {cache: "no-store", signal: current.signal});
      if (!response.ok) throw new Error("unavailable");
      const data = await response.json();
      if (data.strategy_id !== "EVENT_VALUE_PAPER_V2" || data.mode !== "PAPER_ONLY" ||
          ![data.accounts, data.positions, data.recent].every(Array.isArray)) throw new Error("invalid paper ledger");
      if (current !== request) return;
      render(data);
      lastData = data;
    } catch {
      if (current === request) health(lastData, true);
    } finally {
      clearTimeout(timeout);
      if (current === request) {
        request = null;
        if (active && !document.hidden) next = setTimeout(poll, 5000);
      }
    }
  }

  function sync() {
    clearTimeout(next);
    if (active && !document.hidden) poll();
    else if (request) {
      const previous = request;
      request = null;
      previous.abort();
    }
  }
  window.JamesPaper = {setVisible(visible) {
    if (active === visible) return;
    active = visible;
    sync();
  }};
  document.addEventListener("visibilitychange", sync);
})();
