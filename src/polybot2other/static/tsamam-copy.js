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
  const nameSide = (side) => ({BUY:"买入", SELL:"卖出", MANUAL_SELL:"手动模拟卖出", SETTLE:"官方结算"})[side] || side;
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
    byId("exposure").textContent = d.groups.length ? "持仓与待买占用 · " +
      d.groups.map((g) => g.grp + " " + money(g.cost + g.pending)).join(" · ") : "";
    renderPaperPositions();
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

  function renderPaperPositions() {
    if (!paperSnapshot) return;
    const canSell = manualSellAllowed("paper");
    table("holdings", ["市场 / 方向","浮动盈亏","持仓估值","含费成本","份额","盘口买价","盘口时间","操作"],
      paperSnapshot.holdings.map(row => ({...holdingView(row, paperSnapshot.as_of), canSell})), (r) => {
        const rate = r.floating !== null && r.basis > 0 ? 100 * r.floating / r.basis : null;
        const detail = rate === null ? "" : (rate > 0 ? "+" : "") + number(rate, 2) + "%";
        const quoteNote = r.value === null ? "暂无买价" : r.stale ? "报价已过期" : "";
        const pnlNote = [detail, quoteNote].filter(Boolean).join(" · ");
        return [market(r), profitCell(r.floating, pnlNote), money(r.value), money(r.basis),
          qty(r.shares), price(r.mark), when(r.mark_at / 1000), sellButton("paper", r)];
      }, "模拟账户目前空仓。");
    if (paperReadAt && paperSnapshot.last_manual_sell) showSellResult("paper", paperSnapshot.last_manual_sell);
    if (sellScope === "paper" && sellQuote && (!canSell || heldQty("paper", sellToken) !== sellQuote.held_qty)) {
      invalidateQuote("模拟持仓已变化，请重新报价。");
    }
  }

  const precise = (n) => Number.isSafeInteger(n) ? "$" + number(n / scale, 6) : "—";
  const shares = (n) => number(n / scale, 6) + " 份";
  const exactProfit = (n) => Number.isSafeInteger(n) ? (n < 0 ? "−" : n > 0 ? "+" : "") + precise(Math.abs(n)) : "—";

  function manualSellAllowed(scope) {
    if (!visible || submittingSell.has(scope)) return false;
    if (scope === "paper") return paperReadAt > 0 && Date.now() - paperReadAt <= 20000 &&
      typeof paperSnapshot?.paper_control_token === "string" && !!paperSnapshot.paper_control_token;
    return !liveWrite && liveReadAt > 0 && Date.now() - liveReadAt <= 20000 &&
      liveSnapshot.wallet_ready && !liveSnapshot.execution.block_reason && !liveSnapshot.execution.pending_count;
  }

  function positionFor(scope, token) {
    const positions = scope === "paper" ? paperSnapshot?.holdings : liveSnapshot?.execution?.positions;
    return positions?.find(p => p.token === token);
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
    button.addEventListener("click", () => openSell(scope, position.token));
    return button;
  }

  function renderSellPositions() {
    const positions = liveSnapshot?.execution?.positions;
    const canSell = manualSellAllowed("live");
    const rows = (positions || []).map((p) => ({...p, canSell}));
    const empty = !liveReadAt || !Array.isArray(positions) ? "正在核对实盘持仓…" : "暂无 Tsamam 实盘跟单持仓。";
    table("live-holdings", ["市场 / 方向","持仓份额","含费成本","浮动盈亏（按买一，未扣卖出费）","操作"], rows, (p) => {
      const marked = Number.isSafeInteger(p.floating_pnl);
      const markTime = marked && p.mark_at ? when(p.mark_at) + "（北京）" : "";
      const markNote = !marked ? "暂无最新买价" : !liveReadAt ? "上次读取 " + markTime : markTime;
      return [market(p), shares(p.qty), precise(p.basis), profitCell(p.floating_pnl, markNote), sellButton("live", p)];
    }, empty);
    const last = liveSnapshot?.execution?.last_manual_sell;
    if (liveReadAt && last) showSellResult("live", last);
    if (sellScope === "live" && sellQuote && (!canSell || heldQty("live", sellToken) !== sellQuote.held_qty)) {
      invalidateQuote("实盘持仓或委托状态已更新，请重新报价。");
    }
  }

  function saleNotice(scope, field) {
    return byId((scope === "paper" ? "paper-" : "") + "sell-" + field);
  }

  function showSellResult(scope, order) {
    const names = {SUBMITTING:"提交中", PENDING:"已提交，等待核对成交", UNKNOWN:"提交结果待核对",
      FILLED:"已成交 " + shares(order.qty) + "，扣费收入 " + precise(order.net),
      REJECTED:"交易所拒单", UNFILLED:"未成交"};
    const marketName = [order.title, order.outcome].filter(Boolean).join(" · ");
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
    quoteRead = sellQuote = sellToken = sellScope = null;
    const dialog = byId("sell-dialog");
    if (dialog.open) dialog.close();
  }

  function openSell(scope, token) {
    if (!manualSellAllowed(scope)) return;
    const position = positionFor(scope, token);
    if (!position || !(heldQty(scope, token) > 0)) return;
    closeSell();
    sellScope = scope;
    sellToken = token;
    byId("sell-title").textContent = scope === "paper" ? "手动卖出模拟持仓" : "手动卖出实盘持仓";
    byId("sell-confirm").textContent = scope === "paper" ? "确认模拟卖出" : "确认实盘卖出";
    byId("sell-market").textContent = position.title + " · " + position.outcome;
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
    const scope = sellScope, token = sellToken;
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
      const q = await sellRequest(scope, "preview", {token}, ctrl.signal);
      if (quoteRead !== ctrl) return;
      if ((scope === "paper" && q.mode !== "PAPER_ONLY") || q.token !== token || typeof q.quote_id !== "string" || !q.quote_id ||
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
      const order = await sellRequest(scope, "confirm", {quote_id:q.quote_id}, ctrl.signal);
      if (order.quote_id !== q.quote_id || order.token !== q.token || !order.state ||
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
    const ceiling = Number.isSafeInteger(d.capital_ceiling) ? d.capital_ceiling : 100 * scale;
    return "跟单本金上限 " + precise(ceiling) + "，累计净亏损会调低上限，实际按钱包余额与上限中的较小值计算。按该本金预留 20%，单一市场最多 10%，相关方向合计最多 25%。";
  }
  const firstBuyRule = "同一市场首次实盘买入时，若比例金额低于交易所最低要求，将在剩余额度内尝试当前盘口的最小可成交单。该市场已有实盘买入成交后，后续买入按比例跟随。";
  const sellRule = "对方减仓时，按其卖出比例卖出本策略的持仓。关闭后停止跟买和跟卖，保留已有持仓。";

  function renderLive(d) {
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
    if (d.reason) details.push(d.reason);
    if (d.leader_equity > 0) {
      const buy = d.latest_buy;
      if (buy) details.push("最近一笔对方买入 " + precise(buy.leader_notional) + "，按当前比例试算 " + precise(buy.target) + "。");
      else details.push("对方买入 $100 时，按当前比例试算 " + precise(d.per_hundred) + "。");
      details.push("实际下单取决于剩余额度、盘口深度和含费限价。");
    }
    if (d.geo_blocked === true) details.push("交易所地区检查限制下单。");
    details.push("实盘跟单支持 CTF（V1）市场，新协议（V2）市场会跳过。");
    byId("live-example").textContent = details.join(" ");
  }

  function liveControls() {
    renderSellPositions();
    const button = byId("live-toggle");
    const enabled = liveSnapshot?.orders_enabled === true;
    const fresh = liveReadAt > 0 && Date.now() - liveReadAt <= 20000;
    // A stale ON snapshot can still request OFF with revision checking.
    button.disabled = !liveSnapshot || liveWrite || (!fresh && !enabled);
    button.textContent = liveWrite ? "正在更新开关" : enabled ? "关闭实盘跟单" :
      fresh ? "开启实盘跟单" : "等待核实开关";
    if (fresh) {
      button.setAttribute("role", "switch");
      button.setAttribute("aria-label", "Tsamam 实盘跟单");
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
    if (data?.mode !== "LIVE_COPY" || typeof data.orders_enabled !== "boolean" ||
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
      const resp = await fetch("/api/tsamam-copy/live", { cache: "no-store", signal: ctrl.signal });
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
    if (enabled && !window.confirm("开启 Tsamam 实盘跟单？\n确认后，系统将使用真实钱包跟随 Tsamam 的新买卖成交。\n\n" +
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
        body: JSON.stringify({enabled, revision})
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

  function stopPaperRead() {
    clearTimeout(timer);
    if (request) { request.abort(); request = null; }
  }

  async function refresh() {
    if (!visible || request || submittingSell.has("paper")) return;
    const ctrl = new AbortController();
    request = ctrl;
    const timeout = setTimeout(() => ctrl.abort(), 6500);
    try {
      const resp = await fetch("/api/tsamam-copy", { cache: "no-store", signal: ctrl.signal });
      if (!resp.ok) throw Error();
      const data = await resp.json();
      if (data.strategy !== "TSAMAM_COPY_PAPER_V1" || data.mode !== "PAPER_ONLY" || !Array.isArray(data.holdings)) throw Error();
      if (visible && request === ctrl) {
        paperSnapshot = data;
        paperReadAt = Date.now();
        render(data);
        lastGood = data.as_of;
      }
    } catch {
      if (visible && request === ctrl) {
        paperReadAt = 0;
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
