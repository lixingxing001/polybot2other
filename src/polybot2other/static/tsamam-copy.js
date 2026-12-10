(() => {
  "use strict";
  const byId = (id) => document.getElementById("copy-" + id);
  const scale = 1000000;
  // 实盘账本按微份记录，卖单沿用 copy_ledger.LOT 的 0.01 份步长。
  const liveSellLot = scale / 100;
  const isLiveDust = qty => Number.isSafeInteger(qty) && qty > 0 && qty < liveSellLot;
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
  const nameSide = (side) => ({BUY:"买入", SELL:"卖出", EXTERNAL_SELL:"钱包外部卖出", MANUAL_SELL:"手动模拟卖出", SETTLE:"官方结算"})[side] || side;
  const cache = new Map();
  let visible = false;
  let timer;
  let request;
  let lastGood;
  let paperSnapshot, paperReadAt = 0;
  let liveRequest;
  let liveTimer;
  let liveSnapshot;
  let liveReadAt = 0;
  let liveWrite = false;
  let unconfirmedChange = null;
  const primaryLeader = "0x1e461ad274aba0ad9f20730572386acc331624e3";
  let selectedLeader = primaryLeader, accountNames = new Map([[primaryLeader, "Tsamam"]]);
  let paperWrite = false, addingAccount = false, sellLeader = null;
  let principalEditRevision = null;
  let sellScope, sellToken = null, sellQuote = null, quoteRead = null, quoteTimer;
  const submittingSell = new Set();
  const uncertainSales = new Map();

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
  function renderMetrics(id, metrics) {
    const host = byId(id);
    const key = JSON.stringify(metrics);
    if (!host || cache.get(id) === key) return;
    cache.set(id, key);
    host.replaceChildren(...metrics.map(([label, value, detail, pnl]) => {
      const box = node("div");
      const amount = node("strong", value);
      amount.className = profitColor(pnl);
      box.append(node("span", label), amount);
      if (detail) box.append(node("small", detail));
      return box;
    }));
  }
  const holdingHeaders = ["市场 / 方向","跟单账户","浮动盈亏","持仓估值","含费成本","份额","盘口买价","盘口时间","操作"];
  const selectedName = () => accountNames.get(selectedLeader) || selectedLeader;
  const sourceCell = r => cell(r.leader_name || accountNames.get(r.leader || selectedLeader) || "Tsamam",
    r.leader ? r.leader.slice(0,6) + "…" + r.leader.slice(-4) : "");
  const selectedUrl = path => path + (selectedLeader === primaryLeader ? "" : "?leader=" + encodeURIComponent(selectedLeader));
  function holdingProfitCell(floating, basis, quoteNote) {
    const rate = Number.isSafeInteger(floating) && basis > 0 ? 100 * floating / basis : null;
    const percentage = rate === null ? "" : (rate > 0 ? "+" : "") + number(rate, 2) + "%";
    return profitCell(floating, [percentage, quoteNote].filter(Boolean).join(" · "));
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
    byId("paper-title").textContent = selectedName() + " 跟单 · 模拟盘";
    byId("source-link").href = "https://polymarket.com/profile/" + selectedLeader;
    accountControls();
    const surface = byId("status");
    const now = d.as_of;
    const running = d.start && now - d.last_poll <= 15 && !d.feed_error;
    surface.dataset.ok = String(Boolean(running));
    const feedLabel = !d.start ? "正在建立跟单起点" : running ? "正在监听对方新成交" : "公开成交同步延迟";
    surface.textContent = (d.paper_enabled === false ? "模拟跟单已关闭 · " : "") + feedLabel;
    const warnings = [d.feed_error, d.portfolio_error, d.matcher_error, d.settle_error, d.audit?.error, d.index?.error].filter(Boolean);
    if (d.source && now - d.source.at > 120) warnings.push("对方估值过期，买入等待核实");
    if (d.matcher && now - d.matcher > 45) warnings.push("盘口处理延迟");
    const sync = ["上次成功读取 " + when(d.last_poll), "北京时间"];
    if (d.index?.lag != null) sync.push("官方活动索引延迟 " + d.index.lag + " 秒");
    if (warnings.length) sync.push([...new Set(warnings)].join(" · "));
    byId("clock").textContent = sync.join(" · ");
    const a = d.account, c = d.counts, rules = d.rules;
    byId("capital").textContent = "独立模拟盘 · 本金 " + money(rules.initial);
    byId("allocation").textContent = "保留 " + money(rules.reserve) + " 现金。每笔按「对方买入金额 × " +
      money(rules.deploy) + " ÷ 对方总资产」计算，同一市场最多 " + money(rules.market_cap) +
      "，同一风险组最多 " + money(rules.group_cap) + "。同批买单按比例分配剩余额度，手续费和待买金额都占用额度。";
    const total = d.source ? d.source.cash + d.source.marked : 0;
    const totalPnl = Number.isSafeInteger(a.equity) ? a.equity - rules.initial : null;
    const floating = totalPnl === null || !Number.isSafeInteger(a.realized) ? null : totalPnl - a.realized;
    const markNote = a.equity == null ? "部分持仓缺少买价，等待估值" : a.mark_stale ? "含过期盘口估值" : "";
    const metrics = [
      ["我的模拟总资产", money(a.equity), "本金 " + money(rules.initial) + (markNote ? " · " + markNote : "")],
      ["总盈亏", profit(totalPnl), markNote || "已实现盈亏 ＋ 持仓浮动盈亏", totalPnl],
      ["持仓浮动盈亏", profit(floating), markNote || "按买一估值，未扣未来卖出费", floating],
      ["已实现盈亏", profit(a.realized), "卖出或结算后入账，已扣成交费", a.realized],
      ["还能用于跟单", money(a.available), "现金 " + money(a.cash) + " · 保留 " + money(rules.reserve)],
      ["已买入成本", money(a.basis), "待买预留 " + money(a.reserved)],
      ["当前跟随比例", total ? number(100 * rules.deploy / total, 4) + "%" : "—", "对方总资产 " + money(total || null)],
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
    byId("exposure").textContent = d.groups.length ? selectedName() + " 持仓与待买占用 · " +
      d.groups.map((g) => g.grp + " " + money(g.cost + g.pending)).join(" · ") : "";
    renderPaperPositions();
    table("fills", ["市场 / 方向","跟单账户","动作","模拟时间","成交价 / 兑付价","份额","成交额","手续费","本次已实现盈亏"], d.all_fills || d.fills,
      (r) => [market(r), sourceCell(r), nameSide(r.side), when(r.ms / 1000), price(r.price), qty(r.qty), money(r.gross),
        money(r.fee), profitCell(r.pnl, r.side === "BUY" ? "买入时尚未实现" : "")], "还没有模拟成交。");
    const positions = (d.source?.positions || []).filter((r) => r.status === "OPEN");
    byId("source-time").textContent = "公开在持 " + positions.length + " 项 · 更新 " + when(d.source?.at);
    table("source", ["市场 / 方向","对方份额","对方持仓估值"], positions, (r) => [market(r), qty(r.qty), money(r.value)],
      d.source ? "公开账户当前没有在持市场。" : "等待读取公开持仓。");
    table("history", ["市场 / 方向","对方成交时间","动作","对方成交价","对方成交额"], d.history,
      (r) => [market(r, true), when(r.at), nameSide(r.side), price(r.price), money(r.notional)], "尚无启动前的公开记录。");
  }

  function renderPaperPositions() {
    if (!paperSnapshot) return;
    const canSell = manualSellAllowed("paper");
    table("holdings", holdingHeaders,
      (paperSnapshot.all_holdings || paperSnapshot.holdings).map(row => ({...holdingView(row, paperSnapshot.as_of), canSell})), (r) => {
        const quoteNote = r.value === null ? "暂无买价" : r.stale ? "报价已过期" : "";
        return [market(r), sourceCell(r), holdingProfitCell(r.floating, r.basis, quoteNote), money(r.value), money(r.basis),
          qty(r.shares), price(r.mark), when(r.mark_at / 1000), sellButton("paper", r)];
      }, "模拟账户目前空仓。");
    if (paperReadAt) reconcileManualSale("paper", paperSnapshot.manual_sales, paperSnapshot.last_manual_sell);
    if (sellScope === "paper" && sellQuote && (!canSell || heldQty("paper", sellToken) !== sellQuote.held_qty)) {
      invalidateQuote("模拟持仓已变化，请重新报价。");
    }
  }

  const precise = (n) => Number.isSafeInteger(n) ? "$" + number(n / scale, 6) : "—";
  const shares = (n) => number(n / scale, 6) + " 份";
  const exactProfit = (n) => Number.isSafeInteger(n) ? (n < 0 ? "−" : n > 0 ? "+" : "") + precise(Math.abs(n)) : "—";

  function manualSellAllowed(scope) {
    if (!visible || submittingSell.has(scope)) return false;
    if (scope === "paper") return !paperWrite && paperReadAt > 0 && Date.now() - paperReadAt <= 20000 &&
      typeof paperSnapshot?.paper_control_token === "string" && !!paperSnapshot.paper_control_token;
    return !liveWrite && liveReadAt > 0 && Date.now() - liveReadAt <= 20000 &&
      liveSnapshot.wallet_ready && !liveSnapshot.execution.block_reason && !liveSnapshot.pending_anywhere && !liveSnapshot.execution.pending_count;
  }

  function positionFor(scope, token, leader = sellLeader) {
    const positions = scope === "paper" ? (paperSnapshot?.all_holdings || paperSnapshot?.holdings) :
      (liveSnapshot?.all_positions || liveSnapshot?.execution?.positions);
    return positions?.find(p => p.token === token && (p.leader || primaryLeader) === (leader || primaryLeader));
  }

  function heldQty(scope, token) {
    const position = positionFor(scope, token);
    return scope === "paper" ? position?.shares : position?.qty;
  }

  function sellButton(scope, position) {
    const label = scope === "paper" ? "模拟卖出" : "卖出";
    const button = node("button", label);
    button.type = "button";
    const held = scope === "paper" ? position.shares : position.qty;
    button.disabled = !position.canSell || !position.token || !(held > 0);
    button.setAttribute("aria-label", label + " " + position.title + " · " + position.outcome);
    button.addEventListener("click", () => openSell(scope, position.token, position.leader));
    return button;
  }

  function liveHoldingCells(p) {
    const marked = Number.isSafeInteger(p.floating_pnl);
    const value = marked && Number.isSafeInteger(p.basis) ? p.basis + p.floating_pnl : null;
    const quoteNote = !marked ? "暂无最新买价" : p.cached ? "上次读取" : "";
    return [market(p), sourceCell(p), holdingProfitCell(p.floating_pnl, p.basis, quoteNote), precise(value),
      precise(p.basis), shares(p.qty), price(p.mark_price), when(p.mark_at)];
  }

  function renderSellPositions() {
    const execution = liveSnapshot?.execution;
    const positions = liveSnapshot?.all_positions || execution?.positions;
    const canSell = manualSellAllowed("live");
    const cached = !liveReadAt || Date.now() - liveReadAt > 20000;
    const rows = [], dust = [];
    for (const p of positions || []) {
      if (isLiveDust(p.qty)) dust.push({...p, cached});
      else rows.push({...p, canSell, cached});
    }
    const groups = Object.entries(execution?.exposure?.groups || {})
      .filter(([, amount]) => Number.isSafeInteger(amount) && amount > 0)
      .map(([group, amount]) => group + " " + money(amount));
    const notes = ["按买一估值，未扣卖出费"];
    if (groups.length) notes.push(selectedName() + (execution?.positions_pending ? " 账本预留（含待核对成本） · " : " 持仓与挂买占用 · ") + groups.join(" · "));
    if (execution && cached) notes.push("显示上次读取");
    const exposure = byId("live-exposure");
    if (exposure) exposure.textContent = notes.join(" · ");
    const empty = !liveReadAt || !Array.isArray(positions) ? "正在核对实盘持仓…" : "暂无实盘跟单持仓。";
    byId("live-holdings").hidden = rows.length === 0 && dust.length > 0;
    table("live-holdings", holdingHeaders, rows, p => [...liveHoldingCells(p), sellButton("live", p)], empty);
    const details = byId("live-dust");
    details.hidden = dust.length === 0;
    if (dust.length) {
      byId("live-dust-summary").textContent = "不可卖零头 · " + dust.length + " 笔";
      table("live-dust-holdings", holdingHeaders.slice(0, -1), dust, liveHoldingCells, "");
    } else {
      details.open = false;
    }
    const reviews = liveSnapshot?.position_reviews || [];
    const review = byId("live-review");
    review.hidden = !reviews.length;
    if (reviews.length) {
      byId("live-review-summary").textContent = "持仓待核对 · " + reviews.length + " 个市场";
      table("live-review-rows", ["市场 / 方向","涉及账户","钱包实际份额","账本份额","原因"], reviews,
        r => [market(r), r.leader_names.join("、"), Number.isSafeInteger(r.wallet_qty) ? shares(r.wallet_qty) : "待核对",
          shares(r.ledger_qty), r.reason], "");
    }
    if (Array.isArray(liveSnapshot?.position_reviews) && liveReadAt && !rows.length) {
      byId("live-holdings").hidden = false;
      table("live-holdings", holdingHeaders, [], () => [], "当前没有已核实可卖的跟单持仓。");
    }
    table("live-history", ["市场 / 方向","跟单账户","动作","时间（北京）","份额","含费支出 / 应收金额"],
      liveSnapshot?.all_history || [], r => [market(r, true), sourceCell(r), nameSide(r.action), when(r.at),
        qty(r.qty), precise(r.cash)], "暂无实盘成交与结算记录。");
    const last = liveSnapshot?.execution?.last_manual_sell;
    if (liveReadAt) reconcileManualSale("live", liveSnapshot?.manual_sales, last);
    if (sellScope === "live" && sellQuote && (!canSell || heldQty("live", sellToken) !== sellQuote.held_qty)) {
      invalidateQuote("实盘持仓或委托状态已更新，请重新报价。");
    }
  }

  function saleNotice(scope, field) {
    return byId((scope === "paper" ? "paper-" : "") + "sell-" + field);
  }

  function reconcileManualSale(scope, sales, selectedSale) {
    const unknown = uncertainSales.get(scope);
    const receipt = sales?.find(r => r.quote_id === unknown)
      || sales?.find(r => r.leader === selectedLeader) || selectedSale;
    if (receipt) showSellResult(scope, receipt);
  }

  function showSellResult(scope, order) {
    const names = {SUBMITTING:"提交中", PENDING:"已提交，等待核对成交", UNKNOWN:"提交结果待核对",
      FILLED:"已成交 " + shares(order.qty) + "，扣费收入 " + precise(order.net),
      REJECTED:"交易所拒单", UNFILLED:"未成交"};
    const marketName = [order.leader_name, order.title, order.outcome].filter(Boolean).join(" · ");
    const realized = scope === "paper" && Number.isSafeInteger(order.pnl) && order.state === "FILLED"
      ? "本次已实现盈亏 " + exactProfit(order.pnl) : "";
    saleNotice(scope, "result").textContent = [scope === "paper" ? "最近手动模拟卖出" : "最近手动卖出", marketName,
      names[order.state] || "等待核对", realized].filter(Boolean).join(" · ");
    if (uncertainSales.get(scope) === order.quote_id) {
      uncertainSales.delete(scope);
      saleNotice(scope, "feedback").textContent = "";
    }
  }

  function invalidateQuote(message) {
    clearTimeout(quoteTimer);
    sellQuote = null;
    byId("sell-confirm").disabled = true;
    byId("sell-refresh").hidden = false;
    byId("sell-status").textContent = message;
  }

  function closeSell() {
    clearTimeout(quoteTimer);
    if (quoteRead) quoteRead.abort();
    quoteRead = sellQuote = sellToken = sellScope = sellLeader = null;
    const dialog = byId("sell-dialog");
    if (dialog.open) dialog.close();
  }

  function openSell(scope, token, leader) {
    if (!manualSellAllowed(scope)) return;
    const position = positionFor(scope, token, leader || primaryLeader);
    if (!position || !((scope === "paper" ? position.shares : position.qty) > 0)) return;
    if (scope === "live" && isLiveDust(position.qty)) return;
    closeSell();
    sellScope = scope;
    sellToken = token;
    sellLeader = leader || null;
    byId("sell-title").textContent = scope === "paper" ? "手动卖出模拟持仓" : "手动卖出实盘持仓";
    byId("sell-confirm").textContent = scope === "paper" ? "确认模拟卖出" : "确认实盘卖出";
    byId("sell-market").textContent = [position.leader_name, position.title, position.outcome].filter(Boolean).join(" · ");
    byId("sell-dialog").showModal();
    readSellQuote();
  }

  async function sellRequest(scope, action, payload, signal) {
    const control = scope === "paper" ? {"X-Paper-Control": paperSnapshot.paper_control_token} : {"X-Live-Control": liveSnapshot.control_token};
    const response = await fetch("/api/tsamam-copy/" + scope + "/sell/" + action, {
      method: "POST", cache: "no-store", signal,
      headers: {"Content-Type":"application/json", ...control}, body: JSON.stringify(payload)
    });
    const data = await response.json();
    if (!response.ok) throw Object.assign(Error(data.error || "卖出请求暂不可用。"), {rejected: response.status < 500});
    return data;
  }

  async function readSellQuote() {
    const scope = sellScope, token = sellToken, leader = sellLeader;
    if (!token || submittingSell.has(scope) || quoteRead) return;
    if (!manualSellAllowed(scope)) { invalidateQuote(scope === "paper" ? "请等待模拟持仓更新。" : "请等待实盘钱包和委托状态更新。"); return; }
    const ctrl = new AbortController();
    quoteRead = ctrl;
    clearTimeout(quoteTimer);
    sellQuote = null;
    byId("sell-figures").replaceChildren();
    byId("sell-confirm").disabled = true;
    byId("sell-refresh").hidden = true;
    byId("sell-status").textContent = "正在读取可卖份额、买盘和手续费…";
    const timeout = setTimeout(() => ctrl.abort(), 12000);
    try {
      const q = await sellRequest(scope, "preview", leader ? {token, leader} : {token}, ctrl.signal);
      if (quoteRead !== ctrl) return;
      if ((scope === "paper" && q.mode !== "PAPER_ONLY") || (leader && q.leader !== leader) ||
          q.token !== token || typeof q.quote_id !== "string" || !q.quote_id ||
          !manualSellAllowed(scope) || q.held_qty !== heldQty(scope, token) ||
          ![q.held_qty,q.qty,q.limit_price,q.gross,q.basis,q.fee,q.net,q.pnl].every(Number.isSafeInteger) ||
          q.qty <= 0 || q.qty > q.held_qty || q.limit_price <= 0 || q.limit_price > scale ||
          q.basis < 0 || q.fee < 0 || q.net < 0 || q.net !== q.gross - q.fee || q.pnl !== q.net - q.basis ||
          !Number.isFinite(q.expires_at) || q.expires_at * 1000 <= Date.now()) {
        throw Error("持仓或报价已变化，请重新报价。");
      }
      sellQuote = q;
      const figures = [["持仓份额",shares(q.held_qty)],["本次委托卖出",shares(q.qty)],["最低卖价",price(q.limit_price)],
        ["本次份额成本",precise(q.basis)],["预计卖出手续费",precise(q.fee)],["预计扣费收入",precise(q.net)],
        ["预计本次盈亏",exactProfit(q.pnl)]];
      byId("sell-figures").replaceChildren(...figures.flatMap(([k,v]) => [node("dt", k), node("dd", v)]));
      byId("sell-status").textContent = "报价有效至北京时间 " + when(q.expires_at) + "。实际可部分成交，剩余份额继续持有。";
      byId("sell-confirm").disabled = false;
      quoteTimer = setTimeout(() => invalidateQuote("报价已过期，请重新报价。"), Math.max(0, q.expires_at * 1000 - Date.now()));
    } catch (err) {
      if (quoteRead === ctrl) invalidateQuote(err.name === "AbortError" ? "读取报价超时，请重新报价。" : err.message);
    } finally {
      clearTimeout(timeout);
      if (quoteRead === ctrl) quoteRead = null;
    }
  }

  async function confirmSell() {
    const scope = sellScope, q = sellQuote;
    if (!q || submittingSell.has(scope)) return;
    if (!manualSellAllowed(scope) || q.expires_at * 1000 <= Date.now() || heldQty(scope, q.token) !== q.held_qty) {
      invalidateQuote("报价或持仓已变化，请重新报价。");
      return;
    }
    clearTimeout(quoteTimer);
    sellQuote = null;
    submittingSell.add(scope);
    if (scope === "paper") stopPaperRead(); else stopLiveRead();
    closeSell();
    if (scope === "paper") renderPaperPositions(); else renderSellPositions();
    const feedback = saleNotice(scope, "feedback");
    feedback.textContent = scope === "paper" ? "正在核对模拟卖出成交…" : "正在提交手动卖单并核对委托状态…";
    const ctrl = new AbortController();
    const timeout = setTimeout(() => ctrl.abort(), 15000);
    try {
      const order = await sellRequest(scope, "confirm", q.leader ? {quote_id:q.quote_id, leader:q.leader} : {quote_id:q.quote_id}, ctrl.signal);
      if ((q.leader && order.leader !== q.leader) || order.quote_id !== q.quote_id || order.token !== q.token || !order.state ||
          (scope === "paper" && (order.mode !== "PAPER_ONLY" || order.state !== "FILLED" ||
            ![order.qty, order.net, order.pnl].every(Number.isSafeInteger)))) throw Error("回执待核对");
      showSellResult(scope, order);
      feedback.textContent = "";
    } catch (err) {
      if (err.rejected) feedback.textContent = err.message;
      else {
        uncertainSales.set(scope, q.quote_id);
        feedback.textContent = "尚未确认此次卖单的结果，正在核对，请勿重复提交。";
      }
    } finally {
      clearTimeout(timeout);
      submittingSell.delete(scope);
      if (scope === "paper") {
        paperReadAt = 0;
        if (visible) refresh();
      } else {
        liveReadAt = 0;
        liveControls();
        if (visible) refreshLive();
      }
    }
  }
  byId("sell-confirm").addEventListener("click", confirmSell);
  byId("sell-refresh").addEventListener("click", readSellQuote);
  byId("sell-cancel").addEventListener("click", closeSell);
  byId("sell-dialog").addEventListener("cancel", ev => { ev.preventDefault(); closeSell(); });

  function liveBudgetRules(d) {
    const basis = Number.isSafeInteger(d.budget_basis) ? "（当前 " + precise(d.budget_basis) + "）" : "";
    return "每个账户独立计算，跟单本金随真实钱包现金更新" + basis + "。预留 20%，单一市场最多 10%，相关方向合计最多 25%。本账户的持仓成本、挂买及待买预留继续占用额度，所有实际订单共用钱包可用余额。";
  }
  const firstBuyRule = "同一市场首次实盘买入时，若比例金额低于交易所最低要求，将在剩余额度内尝试当前盘口的最小可成交单。该市场已有实盘买入成交后，后续买入按比例跟随。";
  const sellRule = "对方减仓时，按其卖出比例卖出本策略的持仓。关闭后停止跟买和跟卖，保留已有持仓。";

  function renderLive(d) {
    byId("live-title").textContent = selectedName() + " 跟单 · 实盘钱包";
    byId("live-status").textContent = d.wallet_ready ? "已连接钱包 " + d.address : d.reason;
    byId("live-clock").textContent = d.checked_at ? "余额核对 " + when(d.checked_at) + "（北京）" : "";
    const ratio = d.leader_equity > 0 ? number(d.limits.deploy / d.leader_equity * 100, 6) + "%" : "—";
    const metrics = [
      ["真实钱包现金", precise(d.cash)], ["预留 20%", precise(d.limits?.reserve)],
      ["钱包挂单及预留占用", precise(d.reserved)], ["可用于跟单", precise(d.available)],
      ["单一市场上限", precise(d.limits?.market_cap)], ["相关方向上限", precise(d.limits?.group_cap)],
      ["跟随比例", ratio]
    ];
    byId("live-metrics").replaceChildren(...metrics.map(([label, value]) => {
      const box = node("div");
      box.append(node("span", label), node("strong", value));
      return box;
    }));
    byId("live-plan").textContent = liveBudgetRules(d) + firstBuyRule + sellRule;
    const details = [];
    if (Number.isSafeInteger(d.budget_basis)) details.push("当前跟单本金 " + precise(d.budget_basis) + "。");
    const exposure = d.execution?.exposure;
    if (exposure) {
      details.push("本账户持仓成本 " + precise(exposure.open_cost) +
        (d.execution.positions_pending ? "（含待核对成本）" : "") + "，挂买 " +
        precise(exposure.open_buy_reserved) + "，待买预留 " + precise(exposure.waiting_buy_reserved) + "。");
    }
    if (d.reason) details.push(d.reason);
    if (d.leader_equity > 0) {
      const buy = d.latest_buy;
      if (buy) details.push("最近一笔对方买入 " + precise(buy.leader_notional) + "，按当前比例试算 " + precise(buy.target) + "。");
      else details.push("对方买入 $100 时，按当前比例试算 " + precise(d.per_hundred) + "。");
      details.push("实际下单取决于剩余额度、盘口深度和含费限价。");
    }
    if (d.geo_blocked === true) details.push("交易所地区检查限制下单。");
    details.push("实盘支持 V1 和 V2 市场，按账户额度和当前盘口跟随新成交。");
    byId("live-example").textContent = details.join(" ");
  }

  function renderLivePnl(fresh) {
    const execution = liveSnapshot?.execution;
    const realized = execution?.realized_pnl;
    const positions = execution?.positions;
    const fullyPriced = !execution?.positions_pending && Array.isArray(positions) && positions.every(p => Number.isSafeInteger(p.floating_pnl));
    const floating = fullyPriced ? positions.reduce((sum, p) => sum + p.floating_pnl, 0) : null;
    const total = Number.isSafeInteger(realized) && Number.isSafeInteger(floating) ? realized + floating : null;
    const ledgerNote = Number.isSafeInteger(realized) ? "" : "等待核对实盘账本";
    const markNote = execution?.positions_pending ? "钱包持仓或成本归属待核对" : !Array.isArray(positions) ? "等待核对实盘持仓" : fullyPriced ? "" : "持仓缺少有效买价";
    const cached = execution && !fresh ? "上次读取 " + when(liveSnapshot.as_of) : "";
    renderMetrics("live-pnl", [
      ["总盈亏", profit(total), cached || ledgerNote || markNote || "已实现盈亏 ＋ 持仓浮动盈亏", total],
      ["持仓浮动盈亏", profit(floating), cached || markNote || "按买一估值，未扣未来卖出费", floating],
      ["已实现盈亏", profit(realized), cached || ledgerNote || (execution?.positions_pending ? "已入账部分，待核对成交另列" : "卖出或官方结算时计入，已扣成交费"), realized],
    ]);
  }

  function liveControls() {
    accountControls();
    renderSellPositions();
    const button = byId("live-toggle");
    const enabled = liveSnapshot?.orders_enabled === true;
    const fresh = liveReadAt > 0 && Date.now() - liveReadAt <= 20000;
    renderLivePnl(fresh);
    // A stale ON snapshot can still request OFF with revision checking.
    button.disabled = !liveSnapshot || liveWrite || addingAccount || (!fresh && !enabled);
    button.textContent = liveWrite ? "正在更新开关" : enabled ? "关闭实盘跟单" :
      fresh ? "开启实盘跟单" : "等待核实开关";
    if (fresh) {
      button.setAttribute("role", "switch");
      button.setAttribute("aria-label", selectedName() + " 实盘跟单");
      button.setAttribute("aria-checked", String(enabled));
    } else {
      for (const key of ["role", "aria-label", "aria-checked"]) button.removeAttribute(key);
    }
    const output = byId("live-execution");
    if (!fresh) {
      output.textContent = enabled ? "开关状态待核实，上次读取时已开启。" : "正在核实实盘开关。";
      return;
    }
    const e = liveSnapshot.execution;
    const parts = [enabled ? "实盘跟单已开启" : "实盘跟单已关闭"];
    if (e.block_reason) parts.push(e.block_reason);
    if (enabled || e.order_count) {
      parts.push("实盘委托 " + e.order_count + " 笔，待核对 " + e.pending_count + " 笔");
    }
    if (e.last_decision) parts.push(e.last_decision);
    output.textContent = parts.join(" · ");
  }

  function acceptLive(data) {
    if ((data?.leader || primaryLeader) !== selectedLeader || data?.mode !== "LIVE_COPY" || typeof data.orders_enabled !== "boolean" ||
        !Number.isSafeInteger(data.revision) || data.revision < 0 || !data.execution ||
        typeof data.control_token !== "string" || !data.control_token) throw Error("实盘状态不完整");
    liveSnapshot = data;
    liveReadAt = Date.now();
    renderLive(data);
    liveControls();
  }

  function stopLiveRead() {
    clearTimeout(liveTimer);
    if (liveRequest) { liveRequest.abort(); liveRequest = null; }
  }

  async function refreshLive() {
    if (!visible || liveRequest || liveWrite || submittingSell.has("live")) return;
    const ctrl = new AbortController();
    liveRequest = ctrl;
    const timeout = setTimeout(() => ctrl.abort(), 6500);
    try {
      const resp = await fetch(selectedUrl("/api/tsamam-copy/live"), { cache: "no-store", signal: ctrl.signal });
      if (!resp.ok) throw Error();
      const data = await resp.json();
      if (visible && liveRequest === ctrl) {
        acceptLive(data);
        if (unconfirmedChange !== null) {
          byId("live-feedback").textContent = data.orders_enabled === unconfirmedChange
            ? "" : "已重新核实，本次操作未生效。";
          unconfirmedChange = null;
        }
      }
    } catch {
      if (visible && liveRequest === ctrl) {
        liveReadAt = 0;
        renderLive({reason: "钱包连接暂不可用，正在重试"});
        liveControls();
      }
    } finally {
      clearTimeout(timeout);
      if (liveRequest === ctrl) {
        liveRequest = null;
        if (visible) liveTimer = setTimeout(refreshLive, 10000);
      }
    }
  }

  byId("live-toggle").addEventListener("click", async () => {
    liveControls();
    if (!visible || byId("live-toggle").disabled) return;
    const enabled = !liveSnapshot.orders_enabled;
    if (enabled && !window.confirm("开启 " + selectedName() + " 实盘跟单？\n确认后，系统将使用真实钱包跟随该账户的新买卖成交。\n\n" +
        liveBudgetRules(liveSnapshot) + "\n" + firstBuyRule + "\n" + sellRule)) return;
    const {control_token, revision} = liveSnapshot;
    stopLiveRead();
    liveWrite = true;
    liveControls();
    const feedback = byId("live-feedback");
    feedback.textContent = "";
    unconfirmedChange = null;
    const ctrl = new AbortController();
    const timeout = setTimeout(() => ctrl.abort(), 12000);
    let verified = false;
    try {
      const response = await fetch("/api/tsamam-copy/live/settings", {
        method: "POST", cache: "no-store", signal: ctrl.signal,
        headers: {"Content-Type": "application/json", "X-Live-Control": control_token},
        body: JSON.stringify(liveSnapshot.leader ? {enabled, revision, leader:selectedLeader} : {enabled, revision})
      });
      const data = await response.json();
      if (!response.ok) {
        feedback.textContent = data.error || "服务端未确认本次更改。";
      } else {
        acceptLive(data);
        verified = true;
        if (data.orders_enabled !== enabled) feedback.textContent = "开关状态已更新，请核对当前状态。";
      }
    } catch {
      unconfirmedChange = enabled;
      feedback.textContent = "尚未收到开关确认，正在重新核实。";
    } finally {
      clearTimeout(timeout);
      liveWrite = false;
      if (!verified || !visible) liveReadAt = 0;
      liveControls();
      if (visible) refreshLive();
    }
  });

  function principalMicro(value) {
    const match = /^(\d*)(?:\.(\d{1,6}))?$/.exec(value);
    if (!match || (!match[1] && !match[2])) return null;
    const micro = Number(match[1] + (match[2] || "").padEnd(6, "0"));
    return Number.isSafeInteger(micro) && micro > 0 ? micro : null;
  }

  function accountControls() {
    const picker = byId("account-select"), paper = byId("paper-toggle");
    const busy = liveWrite || paperWrite || addingAccount || submittingSell.size > 0;
    const live = new Map((liveSnapshot?.accounts || []).map(a => [a.leader, a]));
    const simulated = new Map((paperSnapshot?.accounts || []).map(a => [a.leader, a]));
    for (const a of [...live.values(), ...simulated.values()]) accountNames.set(a.leader, a.leader_name);
    const options = Array.from(accountNames, ([id, name]) => {
      const flags = [];
      if (live.has(id)) flags.push("实盘" + (live.get(id).enabled ? "开" : "关"));
      if (simulated.has(id)) flags.push("模拟" + (simulated.get(id).enabled ? "开" : "关"));
      return [id, [name, ...flags].join(" · ")];
    });
    const key = JSON.stringify(options);
    if (cache.get("accounts") !== key) {
      picker.replaceChildren(...options.map(([id, label]) => {
        const option = node("option", label); option.value = id; return option;
      }));
      cache.set("accounts", key);
    }
    picker.value = selectedLeader;
    picker.disabled = busy || options.length < 2;
    byId("account-add").disabled = busy || !(liveSnapshot?.control_token || paperSnapshot?.paper_control_token);
    const enabled = paperSnapshot?.paper_enabled;
    const fresh = paperReadAt > 0 && Date.now() - paperReadAt <= 20000;
    paper.disabled = busy || typeof enabled !== "boolean" || !paperSnapshot?.paper_control_token || (!fresh && !enabled);
    paper.textContent = paperWrite === "enabled" ? "正在更新模拟开关" : enabled === true ? "关闭模拟跟单" :
      enabled === false && fresh ? "开启模拟跟单" : "等待读取模拟开关";
    if (fresh && typeof enabled === "boolean") {
      paper.setAttribute("role", "switch");
      paper.setAttribute("aria-label", selectedName() + " 模拟跟单");
      paper.setAttribute("aria-checked", String(enabled));
    } else {
      for (const attr of ["role", "aria-label", "aria-checked"]) paper.removeAttribute(attr);
    }
    const input = byId("principal-input"), save = byId("principal-save");
    const initial = paperSnapshot?.rules?.initial, revision = paperSnapshot?.paper_revision;
    if (fresh && principalEditRevision !== null && principalEditRevision !== revision && !paperWrite) {
      principalEditRevision = null;
      byId("paper-feedback").textContent = "模拟设置已在其他页面更新，请按最新本金重新填写。";
    }
    if (principalEditRevision === null) {
      const digits = Number.isSafeInteger(initial) ? String(initial).padStart(7, "0") : "";
      input.value = digits ? (digits.slice(0,-6) + "." + digits.slice(-6)).replace(/\.?0+$/, "") : "";
    }
    input.disabled = busy || !fresh || !paperSnapshot?.paper_control_token || !Number.isSafeInteger(initial) ||
      !Number.isSafeInteger(revision);
    const target = principalMicro(input.value);
    save.disabled = input.disabled || target === null || target === initial;
    save.textContent = paperWrite === "principal" ? "正在保存本金" : "保存本金";
  }

  function selectAccount(wallet) {
    if (wallet === selectedLeader) return;
    closeSell();
    stopLiveRead();
    stopPaperRead();
    selectedLeader = wallet;
    principalEditRevision = null;
    liveSnapshot = paperSnapshot = null;
    liveReadAt = paperReadAt = lastGood = 0;
    unconfirmedChange = null;
    for (const id of ["live-feedback","paper-feedback","sell-result","sell-feedback","paper-sell-result",
        "paper-sell-feedback","clock","allocation","counts","exposure","source-time"]) byId(id).textContent = "";
    for (const id of ["metrics","decisions","holdings","fills","source","history"]) {
      cache.delete(id);
      byId(id).replaceChildren();
    }
    byId("capital").textContent = "独立模拟盘";
    byId("status").textContent = "正在读取 " + selectedName() + " 的模拟账户";
    byId("paper-title").textContent = selectedName() + " 跟单 · 模拟盘";
    byId("source-link").href = "https://polymarket.com/profile/" + wallet;
    renderLive({reason:"正在读取实盘账户"});
    liveControls();
    if (visible) { refresh(); refreshLive(); }
  }

  byId("account-select").addEventListener("change", () => {
    if (!byId("account-select").disabled) {
      byId("account-feedback").textContent = "";
      selectAccount(byId("account-select").value);
    }
  });

  byId("account-form").addEventListener("submit", async ev => {
    ev.preventDefault();
    const input = byId("account-input"), account = input.value.trim();
    if (!visible || byId("account-add").disabled || !account) return;
    addingAccount = true;
    const feedback = byId("account-feedback");
    feedback.textContent = "正在核对公开账户…";
    accountControls();
    const ctrl = new AbortController();
    const timeout = setTimeout(() => ctrl.abort(), 18000);
    try {
      const token = liveSnapshot?.control_token;
      const resp = await fetch("/api/tsamam-copy/" + (token ? "live/accounts" : "paper/accounts"), {
        method:"POST", cache:"no-store", signal:ctrl.signal,
        headers:{"Content-Type":"application/json", ...(token ? {"X-Live-Control":token} :
          {"X-Paper-Control":paperSnapshot.paper_control_token})}, body:JSON.stringify({account})
      });
      const data = await resp.json();
      if (!resp.ok) throw Error(data.error || "账户添加失败");
      if (typeof data.leader !== "string" || !/^0x[0-9a-f]{40}$/.test(data.leader)) throw Error("账户地址待核实");
      accountNames.set(data.leader, data.leader_name);
      input.value = "";
      feedback.textContent = data.leader_name + " 已在跟单列表中。";
      selectAccount(data.leader);
    } catch (err) {
      feedback.textContent = err.name === "AbortError" ? "添加结果待核实，请查看账户列表。" : err.message;
    } finally {
      clearTimeout(timeout);
      addingAccount = false;
      accountControls();
    }
  });

  byId("paper-toggle").addEventListener("click", async () => {
    accountControls();
    if (!visible || byId("paper-toggle").disabled) return;
    await savePaperSetting("enabled", !paperSnapshot.paper_enabled);
  });

  byId("principal-input").addEventListener("input", () => {
    if (principalEditRevision === null) principalEditRevision = paperSnapshot?.paper_revision ?? null;
    accountControls();
  });
  byId("principal-form").addEventListener("submit", async event => {
    event.preventDefault();
    accountControls();
    if (!visible || byId("principal-save").disabled) return;
    await savePaperSetting("principal", principalMicro(byId("principal-input").value));
  });

  async function savePaperSetting(field, value) {
    const feedback = byId("paper-feedback");
    stopPaperRead();
    paperWrite = field;
    accountControls();
    feedback.textContent = "";
    const ctrl = new AbortController();
    const timeout = setTimeout(() => ctrl.abort(), 10000);
    try {
      const response = await fetch("/api/tsamam-copy/paper/settings", {method:"POST", cache:"no-store", signal:ctrl.signal,
        headers:{"Content-Type":"application/json","X-Paper-Control":paperSnapshot.paper_control_token},
        body:JSON.stringify({leader:selectedLeader, [field]:value, revision:paperSnapshot.paper_revision})});
      const data = await response.json();
      if (!response.ok) throw Error(data.error || "模拟设置尚未更新");
      if (data.mode !== "PAPER_ONLY" || data.leader !== selectedLeader || !Number.isSafeInteger(data.paper_revision) ||
          (field === "enabled" ? data.paper_enabled : data.principal) !== value) throw Error("模拟设置待核实");
      if (field === "enabled") {
        feedback.textContent = selectedName() + (value ? " 已开启模拟跟单。" : " 已关闭模拟跟单。");
        paperSnapshot.paper_enabled = value;
      } else {
        feedback.textContent = selectedName() + " 的模拟本金已调整为 " + precise(value) + "。";
        principalEditRevision = null;
        paperSnapshot.rules.initial = value;
      }
      paperSnapshot.paper_revision = data.paper_revision;
    } catch (err) {
      feedback.textContent = err.name === "AbortError" ? "模拟设置待核实，正在重新读取。" : err.message;
    } finally {
      clearTimeout(timeout);
      paperWrite = false;
      paperReadAt = 0;
      accountControls();
      if (visible) refresh();
    }
  }

  function stopPaperRead() {
    clearTimeout(timer);
    if (request) { request.abort(); request = null; }
  }

  async function refresh() {
    if (!visible || request || paperWrite || submittingSell.has("paper")) return;
    const ctrl = new AbortController();
    request = ctrl;
    const timeout = setTimeout(() => ctrl.abort(), 6500);
    try {
      const resp = await fetch(selectedUrl("/api/tsamam-copy"), { cache: "no-store", signal: ctrl.signal });
      if (!resp.ok) throw Error();
      const data = await resp.json();
      if ((data.wallet || primaryLeader) !== selectedLeader || data.strategy !== "TSAMAM_COPY_PAPER_V1" ||
          data.mode !== "PAPER_ONLY" || !Array.isArray(data.holdings)) throw Error();
      if (visible && request === ctrl) {
        paperSnapshot = data;
        paperReadAt = Date.now();
        render(data);
        lastGood = data.as_of;
      }
    } catch {
      if (visible && request === ctrl) {
        paperReadAt = 0;
        accountControls();
        renderPaperPositions();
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
    if (!visible) closeSell();
    stopPaperRead();
    stopLiveRead();
    liveReadAt = 0;
    liveControls();
    paperReadAt = 0;
    renderPaperPositions();
    if (visible) { refresh(); refreshLive(); }
  } };
})();
