(() => {
  const armNames = {hold: "持有到官方结算", exit: "跟随钱包卖出", both: "两组共同入场"};
  const actionNames = {SIGNAL: "收到买入信号", SKIP: "跳过", BUY: "模拟买入", SELL: "模拟卖出",
    EXIT_SIGNAL: "收到卖出信号", SETTLE: "官方结算"};
  const bands = {"80_97": "80¢ 至 <97¢", "97_100": "97¢ 至 <$1"};
  const comparisonStatus = {OPEN: "两组持仓中", PARTIAL: "一组已退出", CLOSED: "两组均已退出"};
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

  function health(data, disconnected) {
    const h = data?.health || {};
    const status = byId("status");
    const ttl = Math.max(15000, (h.poll_seconds || 5) * 3000);
    const fresh = ms => Number.isFinite(ms) && Date.now() - ms <= ttl;
    const running = h.ok === true && fresh(h.heartbeat_ms) && fresh(h.activity_ms);
    status.dataset.ok = String(!disconnected && running);
    if (disconnected) status.textContent = data ? "读取中断 · 显示上次记录" : "暂时连不上模拟服务 · 正在重试";
    else if (!h.heartbeat_ms) status.textContent = "等待首次后台心跳";
    else if (!fresh(h.heartbeat_ms)) status.textContent = "后台心跳已延迟";
    else status.textContent = running ? "运行中 · 正在监听公开成交" : "后台有心跳 · 数据待更新";
    if (!data) {
      byId("observation").textContent = "尚未取得模拟账本。";
      byId("source-summary").textContent = "暂时无法读取对方公开账本。";
      for (const id of ["positions", "concentration", "bands", "comparisons", "settlements", "recent", "closed", "history"]) {
        byId(id).replaceChildren(el("p", "暂时无法读取记录。", "james-note"));
      }
      return;
    }
    const feed = byId("health");
    feed.replaceChildren(metric("最近后台心跳（北京）", time(h.heartbeat_ms)),
      metric("最近读取钱包成交（北京）", time(h.activity_ms)),
      metric("最近成功取得盘口（北京）", h.books_ms ? time(h.books_ms) : "尚无成功取价记录"));
    const error = byId("errors");
    error.hidden = !h.errors?.length;
    error.textContent = (h.errors || []).join(" · ");
  }

  function observation(data) {
    const node = byId("observation"), recent = data.recent;
    const skip = recent.find(row => row.action === "SKIP");
    const pending = data.pending?.length || 0;
    node.classList.toggle("james-skipped", !!skip);
    const notice = pending ? pending + " 笔信号待处理 · " + (data.pending[0].reason || "等待新盘口") + "。" : "";
    if (skip) node.replaceChildren(el("strong", "最近一次跳过"), " " + time(skip.at_ms) + "（北京） · ",
      market(skip), " · " + (skip.reason || "原因待确认") + "。 " + notice);
    else if (recent[0]) node.textContent = notice + "最近处理 · " + (actionNames[recent[0].action] || recent[0].action)
      + " · " + (recent[0].reason || time(recent[0].at_ms));
    else node.textContent = notice || "正在等启动后的公开买入，首笔信号会在这里显示处理结果。";
  }

  function accounts(data) {
    const cards = ["hold", "exit"].map(id => {
      const a = data.find(item => item.id === id), card = el("section", null, "panel james-account");
      card.append(el("h3", armNames[id]), el("p", id === "hold" ? "买入后等官方结果兑付。"
        : "对方首次卖出同一份额后，按可见买盘尝试退出。", "james-rule"));
      if (!a) { card.append(el("p", "账户账本待更新。", "james-rule")); return card; }
      const profit = el("dl", null, "james-profit");
      profit.append(metric("已实现净盈亏", pnl(a.realized)), metric("持仓浮动盈亏", pnl(a.unrealized)));
      const metrics = el("dl", null, "james-metrics");
      for (const [label, value] of [
        ["账户净值", money(a.equity)], ["可用现金", money(a.cash)], ["未平含费成本", money(a.exposure)],
        ["已结束场次", number(a.settled_events)], ["其中亏损场次", number(a.losses)],
        ["按场结束计的最大回撤", a.settled_events === 0 ? "暂无样本" : money(a.settled_drawdown)],
        ["累计手续费", money(a.fees, false, 4)], ["已结束场均持有", a.settled_events === 0 ? "暂无样本" : duration(a.avg_hold_seconds)],
        ["模拟成交笔数", number(a.fills)],
      ]) metrics.append(metric(label, value));
      card.append(profit, metrics);
      if (a.missing_marks > 0) card.append(el("p", a.missing_marks + " 项持仓缺少有效买价，浮盈与净值待更新。", "james-warn"));
      return card;
    });
    byId("accounts").replaceChildren(...cards);
  }

  function source(data) {
    const s = data.source?.stats;
    const summary = byId("source-summary");
    if (s) {
      summary.textContent = "官方钱包统计 · " + number(s.markets) + " 个市场 · " + number(s.fills) + " 笔成交"
        + " · 累计成交额 " + money(s.volume_usdc) + " · 已实现 " + money(s.realized, true) + " · 未实现 " + money(s.unrealized, true)
        + " · 其他收入 " + money(s.income, true) + " · 总盈亏 " + money(s.economic_pnl, true)
        + " · 数据截至 " + time(s.source_at * 1000) + " · 最近公开成交 " + time(data.source.latest_trade_at * 1000) + "（北京）。";
    } else summary.textContent = "官方钱包累计统计待更新。";
    const errors = data.health?.reference_errors || [];
    byId("reference-errors").hidden = !errors.length;
    byId("reference-errors").textContent = errors.length ? "钱包历史统计更新延迟 · " + errors.join(" · ") : "";
    const closed = data.source?.closed;
    const total = closed && Number.isFinite(closed.total) ? [{...closed, label: "全部已平仓位"}, ...(closed.bands || [])] : [];
    table("closed", ["对方持仓均价", "已平仓位", "盈利占比", "盈利笔数", "亏损笔数", "持平笔数", "盈利合计", "亏损合计", "净盈亏"],
      total, r => [r.label || bands[r.id] || "其他均价", number(r.total), r.total > 0 && Number.isFinite(r.wins) ? number(r.wins / r.total * 100) + "%" : "—", number(r.wins), number(r.losses),
        number(r.flat), money(r.profits, true), money(r.loss_amount, true), pnl(r.net)], "对方已平仓统计待更新。");
    table("history", ["对方成交时间（北京）", "市场", "方向", "动作", "对方成交价", "份额"],
      data.source?.history || [], r => [time(r.at * 1000), market(r), r.outcome || "—", {BUY:"买入",SELL:"卖出"}[r.side] || "—",
        price(r.price), number(r.size)], "尚未取得对方的公开成交记录。");
  }

  function render(d) {
    health(d, false);
    observation(d);
    accounts(d.accounts);
    const now = (d.as_of || 0) * 1000;
    // Hold times are measured at the published snapshot, not advanced against stale marks.
    table("positions", ["模拟账户", "市场", "方向", "建仓时间（北京）", "持有时长", "份额", "含费成本", "买一", "买价时间（北京）", "持仓估值", "浮动盈亏", "退出状态"],
      d.positions.map(r => ({...r, held: Number.isFinite(r.opened_ms) && now ? Math.max(0, (now - r.opened_ms) / 1000) : null})),
      r => [armNames[r.arm] || "—", market(r), r.outcome || "—", time(r.opened_ms), duration(r.held), number(r.shares),
        money(r.basis), price(r.bid), time(r.mark_ms), money(r.value), pnl(r.unrealized),
        r.exit_reason || (r.exit_pending ? "已见卖出 · 等可成交买盘" : r.arm === "hold" ? "等官方结算" : "等对方卖出或官方结算")],
      "两个模拟账户目前都没有持仓。");
    table("concentration", ["模拟账户", "所属事件", "持仓含费成本"], d.concentration || [],
      r => [armNames[r.arm] || "—", r.event || "—", money(r.cost)], "目前没有占用资金的事件。");
    table("bands", ["对方买入成交价", "模拟账户", "信号笔数", "已模拟买入", "已结束场次", "已结束净盈亏"], d.bands || [],
      r => [bands[r.band] || "—", armNames[r.arm] || "—", number(r.signals), number(r.entries), number(r.settled_events), pnl(r.settled_pnl)],
      "等待两个价格分组的统计。");
    table("comparisons", ["建仓时间（北京）", "市场", "方向", "对方买价", "持有到结算净盈亏", "跟随卖出净盈亏", "比较进度"],
      d.comparisons || [], r => [time(r.opened_ms), market(r), r.outcome || "—", price(r.leader_price), pnl(r.hold_pnl),
        pnl(r.exit_pnl), comparisonStatus[r.status] || "待更新"], "尚无两组同时完成模拟买入的信号。");
    table("settlements", ["退出时间（北京）", "模拟账户", "市场", "退出方式", "持有时长", "手续费", "已结束净盈亏"], d.settlements || [],
      r => [time(r.settled_ms), armNames[r.arm] || "—", market(r), {OFFICIAL: "官方结算", WALLET_SELL: "跟随钱包卖出"}[r.closed_by] || "—",
        duration(r.holding_seconds), money(r.fees, false, 4), pnl(r.pnl)], "尚无已完全卖出或结算的模拟持仓。");
    table("recent", ["处理时间（北京）", "市场", "方向", "模拟账户", "动作", "处理原因", "对方价格", "成交或兑付价", "含费金额", "手续费", "信号至执行"],
      d.recent, r => [time(r.at_ms), market(r), r.side || "—", armNames[r.arm] || "—", actionNames[r.action] || r.action || "—",
        el("span", r.reason || "—", r.action === "SKIP" ? "james-reason james-warn" : "james-reason"),
        price(r.leader_price), price(r.price), money(r.amount), money(r.fee, false, 4),
        duration(Number.isFinite(r.delay_ms) ? r.delay_ms / 1000 : null)], "暂无新信号、模拟成交或跳过记录。");
    source(d);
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
      if (data.strategy_id !== "JAMES_EVENT_PAPER_V1" || data.mode !== "PAPER_ONLY" ||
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
