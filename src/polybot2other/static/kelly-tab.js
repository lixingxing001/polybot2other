(() => {
  "use strict";
  const host = document.getElementById("kelly-content");
  const connection = document.getElementById("kelly-connection");
  const displayTags = new Set((
    "section article div p span h2 h3 b strong small br dl dt dd code " +
    "table thead tbody tr th td ul li details summary pre"
  ).split(" "));
  let active = false;
  const limitControl = window.PaperLimit?.mount("kelly", () => active);
  let timer;
  let pending;
  let content;
  let observer;
  let previousObserver;
  let lastMarkup;

  function initView() {
    const root = host.attachShadow({ mode: "open" });
    const styles = document.createElement("link");
    styles.rel = "stylesheet";
    styles.href = "/static/kelly-tab.css?v=3";
    content = document.createElement("div");
    observer = document.createElement("section");
    observer.className = "panel observer";
    observer.setAttribute("aria-label", "信号观察组");
    observer.innerHTML = `<div class="section-title"><h2>信号观察组</h2>
      <span class="observer-status" role="status">正在读取观察记录</span></div>
      <p class="muted">原始分数对照账户，独立模拟资金 $1,000。按原信号保留成交基线，用于比较概率校准前后的表现。<span class="observer-limit"></span></p>
      <div class="observer-metrics"></div><p class="caption observer-time"></p>
      <div class="table-scroll" tabindex="0" aria-label="最近信号与成交"><table>
      <thead><tr><th>信号时间（北京）</th><th>方向</th><th>处理结果</th><th>买入均价</th>
      <th>实际支出（含费）</th><th>手续费</th><th>扣费后盈亏</th></tr></thead><tbody></tbody></table></div>
      <p class="caption observer-empty">正在读取最近信号</p>`;
    const control = document.createElement("section");
    control.className = "panel observer price-control";
    control.setAttribute("aria-label", "校准限价对照");
    control.innerHTML = `<div class="section-title"><h2>校准限价对照</h2></div>
      <p class="muted">用决策前已获官方结果的全部候选估计历史胜率与报价的差距，再结合本场报价估计胜率。用相同的委托盘口、到达盘口和单笔额度核对校准效果。</p>
      <div class="observer-metrics"></div><p class="caption control-calibration"></p>
      <p class="caption control-pair"></p><div class="table-scroll" tabindex="0" aria-label="近期校准限价决定"><table>
        <thead><tr><th>信号时间（北京）</th><th>方向</th><th>处理结果</th><th>保守概率</th><th>限价</th><th>含费成本</th><th>已结盈亏</th></tr></thead><tbody></tbody></table></div>`;
    control.hidden = true;
    root.append(styles, control, observer, content);
    mountLedgerPagination(root);
  }

  const timeFormat = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit",
    minute: "2-digit", second: "2-digit", hourCycle: "h23",
  });
  const bjTime = value => Number.isFinite(value) ? timeFormat.format(value * 1000) : "—";
  const money = (value, places = 2) => value == null ? "—" :
    (value < 0 ? "−$" : "$") + Math.abs(value).toFixed(places);

  function showPriceControl(data) {
    const panel = observer.parentNode.querySelector(".price-control");
    const c = data.price_control;
    panel.hidden = !c;
    if (!c) return;
    const summary = c.summary, train = c.calibration;
    const pct = v => Number.isFinite(v) ? (100*v).toFixed(1) + "%" : "—";
    const err = v => Number.isFinite(v) ? v.toFixed(3) : "—";
    const metrics = [["收到新信号", summary.signals], ["模拟发单", summary.attempts], ["成交", summary.fills],
      ["已结算", summary.settled], ["已结净盈亏", money(summary.pnl)], ["可用现金", money(summary.available)]];
    panel.querySelector(".observer-metrics").replaceChildren(...metrics.map(([name, value]) => {
      const group = document.createElement("div"), label = document.createElement("span"), n = document.createElement("strong");
      label.textContent = name; n.textContent = value;
      if (name === "已结净盈亏") n.className = summary.pnl > 0 ? "positive" : summary.pnl < 0 ? "negative" : "";
      group.append(label,n); return group;
    }));
    panel.querySelector(".control-calibration").textContent = "校准样本 " + (train.n ?? "—") + " 个已结候选 · 逐时验证 "
      + (train.validation_n ?? "—") + " 场 · Brier 误差（越低越好）校准 " + err(train.brier)
      + " / 原分数 " + err(train.raw_brier) + " / 报价 " + err(train.quote_brier) + " · " + train.reason;
    panel.querySelector(".control-pair").textContent = "开始 " + bjTime(c.start_at) + "（北京） · 当前单笔上限 "
      + money(data.stake) + " · 同期原信号观察组已结 " + c.paired_baseline.settled + " 笔，净盈亏 "
      + money(c.paired_baseline.pnl) + (c.previous?.settled ? " · 旧版已结 " + c.previous.settled
        + " 笔，净盈亏 " + money(c.previous.pnl) : "") + (c.recent.length ? "" : " · 等待启动后的首个新信号。");
    const rows = c.recent.map(r => {
      const tr = document.createElement("tr");
      for (const value of [bjTime(r.decision_at), r.side === "Up" ? "涨" : "跌", r.reason, pct(r.prediction.lower),
        Number.isFinite(r.price_limit) ? (r.price_limit*100).toFixed(2) + "¢" : "—", r.qty ? money(r.cost) : "—", money(r.pnl)]) {
        const td = tr.insertCell(); td.textContent = value;
      }
      return tr;
    });
    panel.querySelector("tbody").replaceChildren(...rows);
    panel.querySelector(".table-scroll").hidden = !rows.length;
  }

  function showObserver(data) {
    showPriceControl(data);
    const s = data.summary;
    observer.querySelector(".observer-limit").textContent = Number.isFinite(data.stake)
      ? " 当前单笔含费上限 " + money(data.stake) + "。" : "";
    const status = observer.querySelector(".observer-status");
    status.textContent = data.stale ? "更新中断 · 显示上次记录" :
      data.error || (s.pending ? "正在模拟买入" : s.positions ? "已持仓 · 等官方结算" : "正在监听新信号");
    status.className = "observer-status " + (data.stale || data.error ? "warm" : "good");
    const metrics = observer.querySelector(".observer-metrics");
    const display = [
      ["看到信号", s.signals], ["已模拟发单", s.attempts], ["实际买到", s.fills],
      ["正在持仓", s.positions], ["已结算", s.settled], ["已结算净盈亏", money(s.pnl)],
    ];
    metrics.replaceChildren(...display.map(([name, value], i) => {
      const group = document.createElement("div");
      const title = document.createElement("span");
      const number = document.createElement("strong");
      title.textContent = name;
      number.textContent = value;
      if (i === 5 && s.pnl) number.className = s.pnl > 0 ? "positive" : "negative";
      group.append(title, number);
      return group;
    }));
    observer.querySelector(".observer-time").textContent =
      "开始 " + bjTime(data.start_at) + " · 最近读取信号账本 " + bjTime(data.source_read_at) +
      "（北京时间） · 可用 " + money(s.available) + " · 跳过 " + s.skipped +
      " · 未成交 " + s.unfilled + " · 缺少成交依据 " + s.missing;
    const rows = data.recent.map(row => {
      const tr = document.createElement("tr");
      const result = row.outcome ? (row.side === row.outcome ? "结算赢" : "结算亏") :
        row.reason || "正在检查盘口";
      for (const value of [bjTime(row.decision_at), row.side === "Up" ? "涨" : "跌", result,
        row.price == null ? "—" : (row.price * 100).toFixed(2) + "¢",
        row.quantity ? money(row.cost) : "—", row.quantity ? money(row.fees, 4) : "—", money(row.pnl)]) {
        const td = document.createElement("td");
        td.textContent = value;
        tr.append(td);
      }
      return tr;
    });
    observer.querySelector("tbody").replaceChildren(...rows);
    observer.querySelector(".table-scroll").hidden = !rows.length;
    observer.querySelector(".observer-empty").textContent = rows.length ?
      "显示最近 " + rows.length + " 条信号" : "上线后还没有新的合格信号。收到第一条后，这里会显示买入或跳过的原因。";
    previousObserver = true;
  }

  // Keep the runner's exact figures and labels. Never import scripts, handlers,
  // URLs, custom elements or form controls into the wallet dashboard.
  function copyDisplayNodes(source, target) {
    for (const node of source.childNodes) {
      if (node.nodeType === Node.TEXT_NODE) {
        target.append(node.textContent);
      } else if (node.namespaceURI === "http://www.w3.org/1999/xhtml" && displayTags.has(node.localName)) {
        const element = document.createElement(node.localName);
        for (const name of ["class", "role", "aria-label", "tabindex", "scope", "colspan"]) {
          if (node.hasAttribute(name)) element.setAttribute(name, node.getAttribute(name));
        }
        copyDisplayNodes(node, element);
        target.append(element);
      }
    }
  }

  function explainSampleScope(view) {
    const note = view.querySelector(".overview .status-note > div");
    const diagnostics = view.querySelector(".compact pre");
    if (!note || !diagnostics) return;
    // The runner freezes this probability at decision time. Use that snapshot so
    // a later settlement cannot retroactively change the displayed evidence.
    let prediction;
    try { prediction = JSON.parse(diagnostics.textContent).probability; } catch { return; }
    const bucket = /^MAIN:(Up|Down):score_([0-9]):remaining_(gt|le)_120$/.exec(prediction?.bucket);
    const samples = prediction?.training?.markets;
    if (!bucket || !Number.isSafeInteger(samples) || samples < 0) return;
    const band = Number(bucket[2]);
    const low = (band / 10).toFixed(2);
    const high = ((band + 1) / 10).toFixed(2);
    const label = bucket[1] === "Up" ? "看涨" : "看跌";
    const timeBand = bucket[3] === "gt" ? "超过" : "不超过";
    const scope = document.createElement("p");
    scope.className = "caption";
    scope.textContent = `官方结果合计覆盖所有组。最近候选${label}，分数 ${low} 至${band === 9 ? "" : "不足 "}${high}，距收盘${timeBand} 120 秒。当时同组已结 ${samples} 场。`;
    const val = view.querySelector(".validation-grid > div:nth-child(2) p b");
    if (val && /^\d+ \/ \d+$/.test(val.textContent.trim())) {
      scope.append(" 同组前向验证已有 " + val.textContent.trim() + " 个已结预测。");
    }
    note.append(scope);
  }

  function render(markup) {
    if (markup === lastMarkup) return;
    const template = document.createElement("template");
    template.innerHTML = markup;
    const next = document.createDocumentFragment();
    copyDisplayNodes(template.content, next);
    if (!next.querySelector(".overview") || !next.querySelector(".account-grid")) {
      throw new Error("incomplete Kelly view");
    }
    explainSampleScope(next);
    const scrollers = ".table-scroll, pre";
    const scrolls = [...content.querySelectorAll(scrollers)].map(el => [el.scrollLeft, el.scrollTop]);
    const detailsOpen = content.querySelector("details")?.open;
    const focusable = "summary, [tabindex]";
    const focusIndex = [...content.querySelectorAll(focusable)].indexOf(host.shadowRoot.activeElement);
    content.replaceChildren(next);
    const details = content.querySelector("details");
    if (details && detailsOpen) details.open = true;
    content.querySelectorAll(scrollers).forEach((el, index) => {
      if (scrolls[index]) el.scrollTo(...scrolls[index]);
    });
    if (focusIndex >= 0) content.querySelectorAll(focusable)[focusIndex]?.focus({ preventScroll: true });
    lastMarkup = markup;
  }

  async function refreshKelly(request) {
    try {
      const response = await fetch("/api/kelly-r1/view", { cache: "no-store", signal: request.signal });
      if (!response.ok) throw new Error("service unavailable");
      const { html } = await response.json();
      if (pending !== request) return;
      if (typeof html !== "string" || !html) throw new Error("missing Kelly view");
      render(html);
      connection.textContent = "模拟盘已连接 · 约每 5 秒刷新";
      connection.dataset.stale = "false";
    } catch {
      if (pending !== request) return;
      connection.textContent = lastMarkup ? "连接中断 · 显示上次快照，正在重试" : "暂时读不到凯利模拟盘，正在重试";
      connection.dataset.stale = "true";
    }
  }

  async function refreshObserver(request) {
    try {
      const response = await fetch("/api/kelly-r1/observer", { cache: "no-store", signal: request.signal });
      if (!response.ok) throw new Error("observer unavailable");
      const data = await response.json();
      if (pending === request) showObserver(data);
    } catch {
      if (pending !== request) return;
      const status = observer.querySelector(".observer-status");
      status.textContent = previousObserver ? "连接中断 · 显示上次记录" : "暂时读不到观察组，正在重试";
      status.className = "observer-status warm";
    }
  }

  async function refresh() {
    if (!active || document.hidden || pending) return;
    limitControl?.refresh();
    const request = new AbortController();
    pending = request;
    const timeout = setTimeout(() => request.abort(), 8000);
    await Promise.allSettled([refreshKelly(request), refreshObserver(request)]);
    clearTimeout(timeout);
    if (pending === request) {
      pending = null;
      timer = setTimeout(refresh, 5000);
    }
  }

  function syncVisibility() {
    clearTimeout(timer);
    pending?.abort();
    pending = null;
    if (active && !document.hidden) {
      if (!content) initView();
      refresh();
    } else limitControl?.hide();
  }
  document.addEventListener("visibilitychange", syncVisibility);
  window.KellyPaper = {
    setVisible(value) {
      if (active !== value) {
        active = value;
        syncVisibility();
      }
    },
  };
})();
