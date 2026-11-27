(() => {
  "use strict";
  const byId = (id) => document.getElementById("copy-" + id);
  const scale = 1000000;
  const valid = (x) => x !== null && x !== undefined && Number.isFinite(Number(x));
  const number = (n, decimals = 2) => valid(n) ? Number(n).toLocaleString("zh-CN", { maximumFractionDigits: decimals }) : "—";
  const money = (n) => valid(n) ? (n < 0 ? "−$" : "$") + number(Math.abs(n) / scale, n && Math.abs(n) < 10000 ? 6 : 2) : "—";
  function profit(n) {
    if (!Number.isSafeInteger(n)) return "—";
    const amount = (Math.abs(n) / scale).toLocaleString("zh-CN", {
      minimumFractionDigits: 2, maximumFractionDigits: Math.abs(n) < 10000 ? 6 : 2
    });
    return (n > 0 ? "+$" : n < 0 ? "−$" : "$") + amount;
  }
  const profitColor = (n) => n > 0 ? "positive" : n < 0 ? "negative" : "";
  const price = (p) => valid(p) ? number(p / 10000, 3) + "¢" : "—";
  const qty = (q) => valid(q) ? number(q / scale, 4) : "—";
  const fmtTime = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
  const when = (t) => t ? fmtTime.format(t * 1000) : "—";
  const nameSide = (side) => ({BUY:"买入", SELL:"卖出", SETTLE:"官方结算"})[side] || side;
  const cache = new Map();
  let visible = false;
  let timer;
  let request;
  let lastGood;

  function node(tag, content) {
    const el = document.createElement(tag);
    if (content !== undefined) el.textContent = String(content);
    return el;
  }
  function cell(main, extra) {
    const div = node("div", main);
    if (extra) div.append(node("small", extra));
    return div;
  }
  function profitCell(amount, detail) {
    const div = node("div");
    const figure = node("strong", profit(amount));
    figure.className = profitColor(amount);
    div.append(figure);
    if (detail) div.append(node("small", detail));
    return div;
  }
  function holdingView(row, now) {
    const priced = Number.isSafeInteger(row.mark) && row.mark >= 0 && row.mark <= scale;
    // Match the ledger's integer valuation for each holding before summing the account.
    const value = priced && Number.isSafeInteger(row.shares) && row.shares >= 0
      ? Number(BigInt(row.shares) * BigInt(row.mark) / BigInt(scale)) : null;
    const floating = value === null || !Number.isSafeInteger(row.basis) ? null : value - row.basis;
    const stale = priced && (!row.mark_at || now - row.mark_at / 1000 > 120);
    return { ...row, value, floating, stale };
  }
  function market(r, includeTx = false) {
    const div = cell(r.title, r.outcome);
    if (includeTx && /^0x[\da-f]{64}$/i.test(r.tx)) {
      const link = node("a", "链上成交 ↗");
      link.href = "https://polygonscan.com/tx/" + r.tx;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      div.append(link);
    }
    return div;
  }
  function table(id, headers, rows, cells, empty) {
    const fingerprint = JSON.stringify(rows) + empty;
    if (cache.get(id) === fingerprint) return;
    cache.set(id, fingerprint);
    const host = byId(id);
    if (!rows.length) {
      const el = node("p", empty);
      el.className = "copy-empty";
      host.replaceChildren(el);
      return;
    }
    const tableEl = node("table");
    tableEl.className = "copy-table";
    const header = tableEl.createTHead().insertRow();
    for (const label of headers) {
      const th = node("th", label);
      th.scope = "col";
      header.append(th);
    }
    const body = tableEl.createTBody();
    for (const row of rows) {
      const tr = body.insertRow();
      for (const value of cells(row)) {
        const td = tr.insertCell();
        if (value instanceof Node) td.append(value);
        else td.textContent = value;
      }
    }
    const wrap = node("div");
    wrap.className = "copy-scroller";
    wrap.append(tableEl);
    const oldScroll = host.firstElementChild?.scrollLeft || 0;
    host.replaceChildren(wrap);
    wrap.scrollLeft = oldScroll;
  }
  function render(d) {
    const surface = byId("status");
    const now = d.as_of;
    const running = d.start && now - d.last_poll <= 15 && !d.feed_error;
    surface.dataset.ok = String(Boolean(running));
    surface.textContent = !d.start ? "正在建立跟单起点" : running ? "正在监听对方新成交" : "公开成交同步延迟";
    const warnings = [d.feed_error, d.portfolio_error, d.matcher_error, d.settle_error, d.audit?.error, d.index?.error].filter(Boolean);
    if (d.source && now - d.source.at > 120) warnings.push("对方估值过期，买入等待核实");
    if (d.matcher && now - d.matcher > 45) warnings.push("盘口处理延迟");
    const sync = ["上次成功读取 " + when(d.last_poll), "北京时间"];
    if (d.index?.lag != null) sync.push("官方活动索引延迟 " + d.index.lag + " 秒");
    if (warnings.length) sync.push([...new Set(warnings)].join(" · "));
    byId("clock").textContent = sync.join(" · ");
    const a = d.account, c = d.counts;
    const total = d.source ? d.source.cash + d.source.marked : 0;
    const totalPnl = Number.isSafeInteger(a.equity) ? a.equity - d.rules.initial : null;
    const floating = totalPnl === null || !Number.isSafeInteger(a.realized) ? null : totalPnl - a.realized;
    const markNote = a.equity == null ? "部分持仓缺少买价，等待估值" : a.mark_stale ? "含过期盘口估值" : "";
    const metrics = [
      ["我的模拟总资产", money(a.equity), "初始 " + money(d.rules.initial) + (markNote ? " · " + markNote : "")],
      ["总盈亏", profit(totalPnl), markNote || "已实现盈亏 ＋ 持仓浮动盈亏", totalPnl],
      ["持仓浮动盈亏", profit(floating), markNote || "按买一估值，未扣未来卖出费", floating],
      ["已实现盈亏", profit(a.realized), "卖出或结算后入账，已扣成交费", a.realized],
      ["还能用于跟单", money(a.available), "现金 " + money(a.cash) + " · 保留 $20"],
      ["已买入成本", money(a.basis), "待买预留 " + money(a.reserved)],
      ["当前跟随比例", total ? number(100 * d.rules.deploy / total, 4) + "%" : "—", "对方总资产 " + money(total || null)],
    ];
    const key = JSON.stringify(metrics);
    if (cache.get("metrics") !== key) {
      cache.set("metrics", key);
      byId("metrics").replaceChildren(...metrics.map(([label, figure, detail, pnl]) => {
        const box = node("div");
        const amount = node("strong", figure);
        amount.className = profitColor(pnl);
        box.append(node("span", label), amount, node("small", detail));
        return box;
      }));
    }
    byId("counts").textContent = "观察到 " + c.tracked + " 笔 · 已跟到 " + c.matched + " 笔 · 待处理 " + c.waiting + " 笔";
    table("decisions", ["市场 / 方向","对方成交","发现时间 / 延迟","目标金额或份额","我的模拟成交","结果"], d.recent, (r) => {
      const avg = r.filled ? r.gross * scale / r.filled : null;
      const delta = valid(avg) ? (avg - r.price) * (r.side === "BUY" ? 1 : -1) / 10000 : null;
      return [market(r, true), cell(nameSide(r.side) + " " + price(r.price), when(r.at) + " · " + money(r.notional)),
        cell(when(r.seen_ms / 1000), number(Math.max(0, r.seen_ms / 1000 - r.at), 1) + " 秒后发现"),
        r.side === "BUY" ? money(r.planned) : qty(r.planned) + " 份",
        cell(price(avg), r.filled ? qty(r.filled) + " 份 · " + (delta > 0 ? (r.side === "BUY" ? "买贵 " : "少卖 ") : delta < 0 ? "改善 " : "同价 ") + number(Math.abs(delta), 3) + "¢" : ""),
        cell(r.reason, r.fill_ms ? "成交于 " + when(r.fill_ms / 1000) : "")];
    }, d.start ? "从北京时间 " + when(d.start) + " 开始监听，暂未发现新的公开成交。" : "正在读取账户起点。");
    byId("exposure").textContent = d.groups.length ? "持仓与待买占用 · " +
      d.groups.map((g) => g.grp + " " + money(g.cost + g.pending)).join(" · ") : "";
    table("holdings", ["市场 / 方向","浮动盈亏","持仓估值","含费成本","份额","盘口买价","盘口时间"],
      d.holdings.map((row) => holdingView(row, now)), (r) => {
        const rate = r.floating !== null && r.basis > 0 ? 100 * r.floating / r.basis : null;
        const detail = rate === null ? "" : (rate > 0 ? "+" : "") + number(rate, 2) + "%";
        const quoteNote = r.value === null ? "暂无买价" : r.stale ? "报价已过期" : "";
        const pnlNote = [detail, quoteNote].filter(Boolean).join(" · ");
        return [market(r), profitCell(r.floating, pnlNote), money(r.value), money(r.basis),
          qty(r.shares), price(r.mark), when(r.mark_at / 1000)];
      }, "模拟账户目前空仓。");
    table("fills", ["市场 / 方向","动作","模拟时间","成交价 / 兑付价","份额","成交额","手续费","本次已实现盈亏"], d.fills,
      (r) => [market(r), nameSide(r.side), when(r.ms / 1000), price(r.price), qty(r.qty), money(r.gross),
        money(r.fee), profitCell(r.pnl, r.side === "BUY" ? "买入时尚未实现" : "")], "还没有模拟成交。");
    const positions = (d.source?.positions || []).filter((r) => r.status === "OPEN");
    byId("source-time").textContent = "公开在持 " + positions.length + " 项 · 更新 " + when(d.source?.at);
    table("source", ["市场 / 方向","对方份额","对方持仓估值"], positions, (r) => [market(r), qty(r.qty), money(r.value)],
      d.source ? "公开账户当前没有在持市场。" : "等待读取公开持仓。");
    table("history", ["市场 / 方向","对方成交时间","动作","对方成交价","对方成交额"], d.history,
      (r) => [market(r, true), when(r.at), nameSide(r.side), price(r.price), money(r.notional)], "尚无启动前的公开记录。");
  }

  async function refresh() {
    if (!visible || request) return;
    const ctrl = new AbortController();
    request = ctrl;
    const timeout = setTimeout(() => ctrl.abort(), 6500);
    try {
      const resp = await fetch("/api/tsamam-copy", { cache: "no-store", signal: ctrl.signal });
      if (!resp.ok) throw Error();
      const data = await resp.json();
      if (data.strategy !== "TSAMAM_COPY_PAPER_V1" || data.mode !== "PAPER_ONLY") throw Error();
      if (visible && request === ctrl) { render(data); lastGood = data.as_of; }
    } catch {
      if (visible && request === ctrl) {
        byId("status").textContent = "跟单服务暂时连不上，正在重试";
        byId("status").dataset.ok = "false";
        byId("clock").textContent = lastGood ? "当前展示上次读取的数据 · " + when(lastGood) : "";
      }
    } finally {
      clearTimeout(timeout);
      if (request === ctrl) {
        request = null;
        if (visible) timer = setTimeout(refresh, 2500);
      }
    }
  }
  window.CopyPaper = { setVisible(next) {
    if (visible === next) return;
    visible = next;
    clearTimeout(timer);
    if (request) { request.abort(); request = null; }
    if (visible) refresh();
  } };
})();
