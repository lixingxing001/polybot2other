(() => {
  "use strict";
  const root = document.getElementById("tail-content");
  const buttonId = "tail-refresh";
  const refresh = document.getElementById(buttonId);
  if (!root || !refresh) return;
  let visible = false;
  let timer;
  let request;
  let latest;
  let failure = "";
  const opened = new Set();
  const element = (tag, value, cls) => {
    const node = document.createElement(tag);
    if (value != null) node.textContent = value;
    if (cls) node.className = cls;
    return node;
  };
  function num(value, digits = 2) {
    if (value == null) return "—";
    return Number(value).toLocaleString("zh-CN", { maximumFractionDigits: digits });
  }
  function cash(value) {
    if (value == null) return "—";
    return "$" + num(value);
  }
  function when(seconds) {
    if (!seconds) return "—";
    return new Date(seconds * 1000).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false });
  }
  function cents(value) {
    if (value == null) return "—";
    return num(value * 100, 2) + "¢";
  }
  function table(headings, rows, emptyText) {
    if (!rows.length) return element("p", emptyText, "subtle");
    const wrap = element("div", null, "table-wrap");
    const tab = element("table");
    const head = tab.createTHead().insertRow();
    headings.forEach(name => head.append(element("th", name)));
    const body = tab.createTBody();
    rows.forEach(row => {
      const tr = body.insertRow();
      row.forEach(value => {
        const td = tr.insertCell();
        if (value instanceof Node) td.append(value);
        else td.textContent = value;
      });
    });
    wrap.append(tab);
    return wrap;
  }
  function details(name, content) {
    const box = element("details");
    box.open = opened.has(name);
    box.append(element("summary", name), content);
    box.ontoggle = () => {
      if (!box.isConnected) return;
      if (box.open) opened.add(name);
      else opened.delete(name);
    };
    return box;
  }
  function marketLink(row) {
    if (!row.slug) return "—";
    const link = element("a", cash(row.strike));
    link.href = "https://polymarket.com/event/" + encodeUrl(row.event) + "/" + encodeUrl(row.slug);
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
  }
  function encodeUrl(value) { return encodeURIComponent(String(value)); }
  const names = {
    QUEUED: "挂单排队", CONFIRMING: "核对成交", FILLED: "入场已成交",
    EXPIRED: "挂单已到期", SKIPPED: "本期跳过", MISSED: "错过观察窗口"
  };
  function render() {
    if (!latest) {
      root.replaceChildren(element("p", failure || "正在读取模拟账本…", "subtle"));
      return;
    }
    const d = latest, observation = d.observation || {}, schedule = d.scheduled || {};
    const page = document.createDocumentFragment();
    const stale = d.as_of - d.heartbeat > 180;
    let warning = failure;
    if (!warning && stale) warning = "模拟进程超过三分钟未更新，以下为上次快照。";
    if (!warning && d.feed && !d.feed.ok) warning = d.feed.message;
    if (warning) page.append(element("p", warning, "tail-warning"));
    const info = element("div");
    info.append(element("strong", "每日观察一次"), element("span", "本期观察（北京时间） " + when(schedule.cut)), element("span", "服务更新 " + when(d.heartbeat)));
    info.className = "tail-schedule";
    page.append(info);
    const group = element("div", null, "tail-accounts");
    for (const a of d.accounts) {
      const card = element("article", null, "tail-card");
      card.append(element("h3", a.label),element("span", "已实现净盈亏"),element("strong", cash(a.realized)));
      card.append(element("p", "可用 " + cash(a.available) + " · 挂单预留 " + cash(a.reserve) + " · 持仓成本 " + cash(a.open_cost)));
      card.append(element("p", "估算净值 " + cash(a.equity) + " · 入场 " + a.entries + " 期 · 结算 " + a.settled + " 期"));
      group.append(card);
    }
    page.append(group);
    const title = observation.formal ? "正式观察结果" : "盘前观察";
    page.append(element("h3", title));
    if (!observation.at) {
      page.append(element("p", "等待第一次完整行情"));
    } else {
      let message = observation.reason || (observation.formal ? "已达到入场条件" : "当前报价达到筛选条件，等待正式观察");
      const c = observation.chosen;
      if (c) message += " · 目标 " + cash(c.strike) + " · 看跌参考价 " + cents(c.mid) + " · 历史频率 " + c.hits + "/365（" + num(c.probability * 100, 1) + "%）";
      page.append(element("p", message));
      page.append(element("p", "BTC " + cash(observation.spot) + " · BTC 参考时间 " + when(observation.spot_at) + " · 有参考价 " + observation.strikes.filter(r => r.sample).length + "/" + observation.strikes.length + " 个目标", "subtle"));
      page.append(details("各目标价与报价", table(["BTC 目标","看跌参考价","历史跌幅频率"], (observation.strikes || []).map(r => [cash(r.strike),cents(r.mid), num(r.probability*100, 1) + "%"]), "暂无行情")));
    }
    page.append(element("h3", "逐期决定与持仓"));
    const coverage = d.coverage;
    page.append(element("p", "累计记录 " + coverage.observed + " 期 · 发出模拟挂单 " + coverage.ordered + " 期 · 买到 " + coverage.filled + " 期", "subtle"));
    if (coverage.unfilled_resolved) {
      page.append(element("p", "挂单未买到且已公布结果 " + coverage.unfilled_resolved + " 期，其中看跌合约兑付 $1 的有 " + coverage.unfilled_wins + " 期。"));
    }
    const rows = d.rounds.map(r => [r.day, marketLink(r), names[r.status] || r.status, r.issue || r.reason || "—", num(r.ahead/d.scale), num(r.filled/d.scale), num(r.recovered_qty/d.scale), cash(r.exit_fee/d.scale), r.settlement ? cents(r.settlement.payout/d.scale) : "—"]);
    page.append(table(["到期日（纽约）","目标价","入场状态","原因","排在前方的份额","买入份额","翻倍组卖出","卖出手续费","官方兑付 / 份"], rows, "还没有正式决定。到观察时间后，这里会记录入场或跳过原因。"));
    page.append(details("公开成交依据", table(["纽约到期日","成交时间（北京）","成交价","前方消耗","模拟买入份额","交易哈希"], d.prints.map(r=>[r.day,when(r.ts),cents(r.price/d.scale),num(r.queue_used/d.scale),num(r.fill/d.scale),r.tx]), "尚无消耗队列的公开卖出成交")));
    page.append(element("p", "两组各有模拟资金 " + cash(d.accounts[0].initial) + "。每期最多投入 " + cash(d.stake) + "，同方向上限 " + cash(d.cap) + "。两组使用同一笔挂单成交。结算前 24 小时选取最接近 5 美分的 3～7 美分报价。过去 365 个日涨跌幅中，同等跌幅的发生频率须领先报价至少 3 个百分点。", "subtle"));
    root.replaceChildren(page);
  }
  async function load() {
    if (!visible || document.hidden || request) return;
    const ctl = new AbortController();
    request = ctl;
    const timeout = setTimeout(() => ctl.abort(), 5500);
    try {
      const response = await fetch("/api/tail-r1", {signal:ctl.signal,cache:"no-store"});
      if (!response.ok) throw new Error("暂不可用");
      const d = await response.json();
      if (d.strategy !== "TAIL_R1_DAILY_PAPER_V1" || d.mode !== "PAPER_ONLY") throw new Error("资料不符");
      latest = d; failure = "";
    } catch {
      failure = "尾部策略服务暂不可用，正在重试。";
    } finally {
      clearTimeout(timeout);
      request = null;
      if (visible) render();
    }
  }
  window.TailPaper = {setVisible(value) {
    visible = value;
    clearInterval(timer);
    if (visible) { render(); load(); timer = setInterval(load, 15000); }
  }};
  refresh.addEventListener("click",load);
  document.addEventListener("visibilitychange",() => { if (!document.hidden) load(); });
})();
