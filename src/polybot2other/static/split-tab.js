(() => {
  const arms = {
    split: {name: "双边拆分挂卖", rule: "开盘前按本场额度拆出等量涨、跌份额，各挂 80¢ 卖出。排在前面的卖单消化后才计成交，剩余份额等官方结算。"},
    copy: {name: "钱包卖出跟随", rule: "arcsine-barrister 公开卖出涨，就尝试买跌；卖出跌，就尝试买涨。每个市场最多买一次，含费支出受本场额度限制。"},
  };
  const actionNames = {
    SPLIT: "拆分", POST: "挂出卖单", SIGNAL: "收到公开卖出", BUY: "模拟买入",
    SELL: "模拟卖出", SKIP: "跳过", RESET: "重置排队", SETTLE: "官方结算",
  };
  const fills = new Set(["BUY", "SELL", "SETTLE"]);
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
  const armName = arm => arms[arm]?.name || "—";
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
    const ready = h.ok === true && [h.heartbeat_ms, h.books_ms, h.tape_ms, h.leader_ms].every(fresh);
    const status = byId("status");
    status.dataset.ok = String(!disconnected && ready && h.quotes_fresh !== false);
    if (disconnected) {
      status.textContent = data ? "读取中断 · 显示上次记录" : "暂时连不上模拟服务 · 自动重试中";
    } else if (!fresh(h.heartbeat_ms)) {
      status.textContent = h.heartbeat_ms ? "后台心跳已延迟" : "等待首次后台心跳";
    } else if (ready && h.quotes_fresh === false) {
      status.textContent = "运行中 · 盘口报价过期或缺档";
    } else {
      status.textContent = ready ? "运行中 · 正在观察市场" : "后台有心跳 · 部分数据待更新";
    }
    if (!data) {
      byId("market").textContent = "暂时无法读取市场行情。";
      for (const id of ["research", "settlements", "positions", "fills", "copy-costs", "decisions"]) {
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
      metric("最近读取公开成交", age(h.tape_ms)), metric("最近读取对方钱包", age(h.leader_ms)),
    );
    const errors = Array.isArray(h.errors) ? h.errors : [];
    const detail = byId("health-detail");
    detail.hidden = !errors.length;
    detail.textContent = errors.join(" · ");
  }

  function accountCards(accounts) {
    const cards = Object.entries(arms).map(([id, info]) => {
      const account = accounts.find(a => a.id === id);
      const card = el("section", null, "panel split-account");
      card.append(el("h3", info.name), el("p", info.rule, "split-rule"));
      if (!account) {
        card.append(el("p", "等待读取该账户账本。", "split-empty"));
        return card;
      }
      const profit = el("dl", null, "split-profit");
      profit.append(metric("已实现盈亏", pnl(account.realized)), metric("浮动盈亏", pnl(account.unrealized)));
      const metrics = el("dl", null, "split-balances");
      for (const [label, value] of [
        ["起始资金", money(account.initial)], ["账户净值", money(account.equity)],
        ["可用现金", money(account.cash)], ["持仓成本", money(account.exposure)],
        ["其中挂卖成本", money(account.reserved)], ["模拟成交笔数", number(account.fills)],
      ]) metrics.append(metric(label, value));
      card.append(profit, metrics);
      if (account.missing_marks > 0) {
        card.append(el("p", number(account.missing_marks) + " 项持仓缺少估值所需的买价。", "split-warning"));
      }
      return card;
    });
    byId("accounts").replaceChildren(...cards);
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

  function research(data) {
    table("research", ["模拟账户", "已结算场次", "逐场结算净盈亏", "按逐场结算计算的最大回撤", "累计手续费", "假设返佣", "信号与跳过"],
      data.accounts, a => [
        armName(a.id), number(a.settled_events), pnl(a.settled_pnl),
        a.settled_events === 0 ? "暂无结算样本" : money(a.settled_drawdown),
        money(a.fees, false, 4), money(a.rebates),
        a.id === "split" ? "跳过拆分 " + number(a.skipped) + " 场 · 拆后整场未卖出 " + number(a.unfilled_events) + " 场"
          : "纳入 " + number(a.signals) + " 笔卖出信号 · 跳过 " + number(a.skipped) + " 笔",
      ], "等待读取两个账户的结算统计。");
    table("settlements", ["结算时间（北京）", "模拟账户", "市场（北京）", "本场额度", "模拟成交笔数", "手续费", "整场净盈亏"],
      data.settlements || [], r => [time(r.settled_ms), armName(r.arm), market(r.slug), money(r.budget_usd), number(r.fills),
        money(r.fees, false, 4), pnl(r.pnl)], Array.isArray(data.settlements) ? "尚无整场结算记录。" : "等待读取逐场结算明细。");
  }

  function copyCosts(rows) {
    const duration = value => Number.isFinite(value) ? number(value / 1000, 3) + " 秒" : "—";
    table("copy-costs", ["模拟买入时间（北京）", "市场（北京）", "我们买入", "对方卖价", "对边等价买价", "模拟买入均价", "每份含费成本", "含费价差", "发现延迟", "执行延迟"],
      rows, r => [time(r.at_ms), market(r.slug), direction(r.side), price(r.leader_price),
        price(r.expected_price), price(r.price), price(r.effective_price),
        Number.isFinite(r.price_gap) ? (r.price_gap > 0 ? "+" : "") + price(r.price_gap) : "—",
        duration(r.observation_delay_ms), duration(r.delay_ms)],
      "最近记录中暂无跟随买入。模拟买到后，这里会显示价差与延迟。");
  }

  function render(data) {
    health(data);
    accountCards(data.accounts);
    research(data);
    table("positions", ["模拟账户", "市场（北京）", "本场额度", "方向", "份额", "持仓成本", "买一", "持仓估值", "浮动盈亏"],
      data.positions, r => [armName(r.arm), market(r.slug), money(r.budget_usd), direction(r.outcome), number(r.shares),
        money(r.basis), price(r.bid), money(r.value), pnl(r.unrealized)], "两个模拟账户当前都没有持仓。");
    const recent = [...data.recent].sort((a, b) => b.at_ms - a.at_ms);
    copyCosts(data.copy_entries || recent.filter(r => r.arm === "copy" && r.action === "BUY"));
    table("fills", ["记录时间（北京）", "模拟账户", "市场（北京）", "动作", "方向", "成交或兑付价", "份额", "含费金额", "手续费", "成交或结算依据"],
      recent.filter(r => fills.has(r.action)), r => [
        time(r.at_ms), armName(r.arm), market(r.slug), actionNames[r.action], direction(r.side), price(r.price),
        number(r.shares), money(r.amount), money(r.fee, false, 4), detail(r),
      ], "最近记录中暂无模拟成交或官方结算。");
    table("decisions", ["记录时间（北京）", "模拟账户", "市场（北京）", "本场额度", "动作", "方向", "价格", "前方排队份额", "决定与依据"],
      recent.filter(r => !fills.has(r.action)), r => [time(r.at_ms), armName(r.arm), market(r.slug), money(r.budget_usd),
        actionNames[r.action] || r.action || "—", direction(r.side), price(r.price), number(r.queue), detail(r)],
      "最近记录中暂无判断或挂单。");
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
      if (data.mode !== "PAPER_ONLY" || data.strategy_id !== "ARCSINE_SPLIT_PAPER_V1" ||
          ![data.accounts, data.positions, data.recent].every(Array.isArray)) throw new Error("invalid ledger");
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
