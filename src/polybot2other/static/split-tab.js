(() => {
  const actionNames = {SIGNAL: "钱包信号", BUY: "模拟买入", SKIP: "跳过", SETTLE: "官方结算"};
  const beijing = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit",
    minute: "2-digit", second: "2-digit", hourCycle: "h23",
  });
  const byId = id => document.getElementById("split-" + id);
  const number = (value, digits = 2) => Number.isFinite(value)
    ? value.toLocaleString("zh-CN", {maximumFractionDigits: digits}) : "—";
  const money = (value, signed = false, digits = 2) => Number.isFinite(value)
    ? (value < 0 ? "−$" : signed && value > 0 ? "+$" : "$") + Math.abs(value).toFixed(digits) : "—";
  const price = value => Number.isFinite(value) ? number(value * 100, 3) + "¢" : "—";
  const time = millis => Number.isFinite(millis) && millis > 0 ? beijing.format(millis) : "—";
  const direction = side => ({Up: "涨", Down: "跌"}[side] || "—");
  const snapshotTables = new Map();

  let selected = false;
  let timer = null;
  let pending = null;
  let lastData = null;
  const limitControl = window.PaperLimit?.mount("split", () => selected);

  function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function pnl(value) {
    return el("strong", money(value, true), value > 0 ? "split-positive" : value < 0 ? "split-negative" : "");
  }

  function market(slug) {
    if (!/^btc-updown-5m-\d+$/.test(slug || "")) return el("span", slug || "—");
    const start = Number(slug.split("-").pop()) * 1000;
    const link = el("a", "BTC " + time(start) + " 起");
    link.href = "https://polymarket.com/event/" + slug;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.title = slug;
    return link;
  }

  function metric(label, value) {
    const item = el("div");
    const dd = el("dd");
    dd.append(value);
    item.append(el("dt", label), dd);
    return item;
  }

  function age(ms) {
    if (!Number.isFinite(ms) || ms <= 0) return "等待首次更新";
    return time(ms) + " · " + number(Math.max(0, Math.floor((Date.now() - ms) / 1000))) + " 秒前";
  }

  function health(data, disconnected = false) {
    const h = data?.health || {};
    const limit = Math.max(15000, (Number.isFinite(h.poll_seconds) ? h.poll_seconds : 5) * 3000);
    const fresh = ms => Number.isFinite(ms) && ms > 0 && Date.now() - ms <= limit;
    const ready = h.ok === true && [h.heartbeat_ms, h.books_ms, h.wallet_ms].every(fresh);
    const status = byId("status");
    status.dataset.ok = String(!disconnected && ready && h.quotes_fresh !== false);
    if (disconnected) {
      status.textContent = data ? "读取中断 · 显示上次记录" : "暂时连不上模拟服务 · 自动重试中";
    } else if (!fresh(h.heartbeat_ms)) {
      status.textContent = h.heartbeat_ms ? "后台心跳已延迟" : "等待首次后台心跳";
    } else if (ready && h.quotes_fresh === false) {
      status.textContent = "运行中 · 盘口报价过期或缺档";
    } else {
      status.textContent = ready ? "运行中 · 正在核对钱包净方向" : "后台有心跳 · 部分数据待更新";
    }
    if (!data) {
      byId("market").textContent = "暂时无法读取市场行情。";
      for (const id of ["settlements", "positions", "fills", "decisions"]) {
        byId(id).replaceChildren(el("p", "尚未取得模拟账本。", "split-empty"));
      }
      return;
    }
    const line = byId("market");
    line.replaceChildren("当前市场 ", market(h.market), "（北京时间）");
    for (const outcome of ["Up", "Down"]) {
      const q = h.quotes?.[outcome];
      line.append(el("span", direction(outcome) + "  买一 " + price(q?.bid) + " / 卖一 " + price(q?.ask)
        + " · 报价 " + time(q?.source_ms), "split-book"));
    }
    byId("feed").replaceChildren(
      metric("最近后台心跳", age(h.heartbeat_ms)), metric("最近读取盘口", age(h.books_ms)),
      metric("最近读取跟单钱包", age(h.wallet_ms)), metric("恢复跟单时间（北京）", time(data.resumed_ms)),
    );
    const errors = Array.isArray(h.errors) ? h.errors : [];
    const detail = byId("health-detail");
    detail.hidden = !errors.length;
    detail.textContent = errors.join(" · ");
  }

  function accountCard(account, flow) {
    const card = el("section", null, "panel split-account");
    card.append(el("h3", "旧跟单组 · arcsine-barrister"), el("p",
      "买涨和卖跌计入偏涨份额，买跌和卖涨计入偏跌份额。至少两笔不同秒的独立成交支持同向，同向份额达到反向两倍，且最新一秒继续同向时，按含费限价尝试买入。每场一次，持有至结算。", "split-rule"));
    const profit = el("dl", null, "split-profit");
    profit.append(metric("累计已实现净盈亏", pnl(account.realized)), metric("持仓浮动盈亏", pnl(account.unrealized)));
    const metrics = el("dl", null, "split-balances");
    for (const [label, value] of [
      ["起始资金", money(account.initial)], ["账户净值", money(account.equity)], ["可用现金", money(account.cash)],
      ["持仓成本", money(account.exposure)], ["累计模拟买入", number(account.fills)], ["已结算场次", number(account.settled_events)],
      ["累计手续费", money(account.fees, false, 4)], ["按结算计算的最大回撤", money(account.settled_drawdown)],
      ["收到信号 / 跳过", number(account.signals) + " / " + number(account.skipped)],
    ]) metrics.append(metric(label, value));
    card.append(profit, metrics);
    if (flow) {
      if (account.cash < 1) card.append(el("p", "可用现金 " + money(account.cash, false, 5)
        + "，低于 $1 最低委托金额。继续记录满足成交条件的报价。", "split-warning"));
      card.append(el("p", "净方向规则自 " + time(flow.since_ms) + "（北京）起 · 有可成交报价 "
        + number(flow.quotes) + " 场 · 已结 " + number(flow.settled) + " 场 · 按本场额度测算的扣费盈亏 "
        + money(flow.quote_pnl, true) + "。报价测算假设每场都有足额预算，账户盈亏只计实际模拟成交。", "split-rule"));
    }
    if (account.missing_marks > 0) {
      card.append(el("p", number(account.missing_marks) + " 项持仓等待最新买价估值。", "split-warning"));
    }
    byId("accounts").replaceChildren(card);
  }

  function table(id, headings, data, cells, empty) {
    // Preserve horizontal scroll and text selection between identical ledger updates.
    const key = JSON.stringify(data.length ? data : empty);
    if (snapshotTables.get(id) === key) return;
    snapshotTables.set(id, key);
    const target = byId(id);
    if (data.length === 0) {
      target.removeAttribute("tabindex");
      target.replaceChildren(el("p", empty, "split-empty"));
      return;
    }
    const table = el("table");
    const tr = table.createTHead().insertRow();
    for (const label of headings) {
      const cell = el("th", label);
      cell.scope = "col";
      tr.append(cell);
    }
    const tbody = table.createTBody();
    for (const row of data) {
      const tr = tbody.insertRow();
      for (const value of cells(row)) tr.insertCell().append(value);
    }
    target.tabIndex = 0;
    target.replaceChildren(table);
  }

  function detail(row) {
    const cell = el("div", row.reason || "—", "split-evidence");
    if (row.key) cell.append(el("small", row.key));
    return cell;
  }

  function render(data) {
    health(data);
    accountCard(data.accounts[0], data.net_flow);
    table("positions", ["市场（北京）", "本场额度", "方向", "份额", "持仓成本", "买一", "持仓估值", "浮动盈亏"],
      data.positions, r => [market(r.slug), money(r.budget_usd), direction(r.outcome), number(r.shares),
        money(r.basis), price(r.bid), money(r.value), pnl(r.unrealized)], "旧跟单组当前没有持仓。");
    table("settlements", ["结算时间（北京）", "市场（北京）", "本场额度", "买入笔数", "手续费", "整场净盈亏"],
      data.settlements, r => [time(r.settled_ms), market(r.slug), money(r.budget_usd), number(r.fills),
        money(r.fees, false, 4), pnl(r.pnl)], "尚无已结算场次。");
    table("fills", ["记录时间（北京）", "市场（北京）", "动作", "方向", "信号参考价", "成交或兑付价", "份额", "含费金额", "手续费", "依据"],
      data.fills, r => [time(r.at_ms), market(r.slug), actionNames[r.action], direction(r.side), price(r.expected_price),
        price(r.price), number(r.shares), money(r.amount), money(r.fee, false, 4), detail(r)], "尚无模拟成交。");
    table("decisions", ["记录时间（北京）", "市场（北京）", "本场额度", "动作", "目标方向", "依据"],
      data.recent, r => [time(r.at_ms), market(r.slug), money(r.budget_usd), actionNames[r.action] || r.action,
        direction(r.side), detail(r)], "正在等待钱包净方向信号。");
  }

  async function poll() {
    if (!selected || document.hidden || pending) return;
    limitControl?.refresh();
    const request = new AbortController();
    pending = request;
    const timeout = setTimeout(() => request.abort(), 4500);
    try {
      const response = await fetch("/api/split-r1", {cache: "no-store", signal: request.signal});
      if (!response.ok) throw new Error("offline");
      const data = await response.json();
      if (data.mode !== "PAPER_ONLY" || data.strategy_id !== "ARCSINE_SPLIT_COPY_PAPER_V3" ||
          !Array.isArray(data.accounts) || data.accounts.length !== 1 || data.accounts[0]?.id !== "copy" ||
          ![data.positions, data.settlements, data.fills, data.recent].every(Array.isArray)) throw new Error("invalid ledger");
      if (pending !== request) return;
      render(data);
      lastData = data;
    } catch {
      if (pending === request) health(lastData, true);
    } finally {
      clearTimeout(timeout);
      if (pending === request) {
        pending = null;
        if (selected && !document.hidden) timer = setTimeout(poll, 5000);
      }
    }
  }

  function sync() {
    clearTimeout(timer);
    if (selected && !document.hidden) {
      poll();
    } else {
      limitControl?.hide();
      if (pending) {
        const request = pending;
        pending = null;
        request.abort();
      }
    }
  }
  window.SplitPaper = {setVisible(value) {
    if (value === selected) return;
    selected = value;
    sync();
  }};
  document.addEventListener("visibilitychange", sync);
})();
