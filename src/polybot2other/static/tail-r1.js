(() => {
  "use strict";
  const root = document.getElementById("tail-content");
  const refresh = document.getElementById("tail-refresh");
  const activity = document.getElementById("tail-activity");
  if (!root || !refresh || !activity) return;
  const fields = Object.fromEntries(["state", "state-detail", "heartbeat", "heartbeat-age", "scan",
    "scan-detail", "cut", "countdown"].map(key => [key, document.getElementById("tail-" + key)]));
  const beijing = new Intl.DateTimeFormat("zh-CN", {timeZone:"Asia/Shanghai", dateStyle:"short", timeStyle:"medium", hour12:false});
  let visible = false;
  let pollTimer, clockTimer;
  let request;
  let latest;
  let clockOrigin;
  let failure = "";
  let quote;
  const quotes = window.TailIntraday.watchQuotes("tail-daily-quotes", "/api/tail-r1/quotes", "TAIL_R1_DAILY_PAPER_V1", value => { quote = value; updateActivity(); });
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
    return beijing.format(new Date(seconds * 1000));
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
  function age(seconds) {
    const value = Math.max(0, Math.floor(seconds));
    if (value < 60) return value + " 秒前";
    if (value < 3600) return Math.floor(value / 60) + " 分 " + value % 60 + " 秒前";
    return Math.floor(value / 3600) + " 小时 " + Math.floor(value / 60) % 60 + " 分前";
  }
  function activityState(d, now, unavailable, quote) {
    if (unavailable) return ["error", "页面连接中断，正在重试", d ? "以下是服务器上次返回的记录。" : "暂时无法读取服务器上的模拟盘状态。"];
    if (!d) return ["wait", "正在连接模拟盘", "正在读取服务器状态。"];
    if (!d.heartbeat || d.heartbeat > now + 2 || now - d.heartbeat > 180) {
      return ["error", "后台心跳待确认", "页面能连上服务器，但还没有有效的近期心跳。"];
    }
    if (quote && quote.event === d.scheduled?.event && !quote.ok) return ["warn", "后台运行中 · 行情暂时不可用", quote.message];
    if (d.feed?.ok === false && (now >= d.scheduled?.cut || !quote?.ok)) return ["warn", "后台运行中 · 行情读取失败", d.feed.message || "正在重试公开行情接口。"];
    const current = d.rounds.find(r => r.day === d.scheduled?.day);
    const obs = d.observation;
    const samePeriod = obs && obs.day === d.scheduled?.day;
    const hasQuote = quote && quote.event === d.scheduled?.event;
    const lastScan = hasQuote ? quote.at : samePeriod && obs.at;
    const deadline = hasQuote || d.quote_interval === 3 ? 12 : 180;
    if (!current && lastScan && now - lastScan > deadline) return ["warn", "后台运行中 · 行情扫描延迟", "最近一次成功扫描已超过 " + deadline + " 秒。"];
    const problem = d.rounds.find(r => !r.settlement && r.issue);
    if (problem) return ["warn", "后台运行中 · 有记录待核对", problem.day + " 到期合约 · " + problem.issue];
    const order = d.rounds.find(r => r.status === "QUEUED" || r.status === "CONFIRMING");
    if (order) {
      if (order.status === "CONFIRMING" || now >= order.expires) {
        return ["ok", "后台运行中 · 正在核对成交", "挂单已到期，正在核对有效期内的公开成交。"];
      }
      return ["ok", "后台运行中 · 模拟挂单排队中", "正在核对同价主动卖单，轮到本单的份额才会记为买入。"];
    }
    const held = d.rounds.find(r => r.filled > 0 && !r.settlement);
    if (held) {
      if (now >= held.end_at) return ["ok", "后台运行中 · 等待官方结算", "已有模拟持仓，正在查询到期合约的官方结果。"];
      return ["ok", "后台运行中 · 正在跟踪持仓", "已有模拟买入，正在跟踪可卖价格和合约到期时间。"];
    }
    if (current) return ["ok", "后台运行中 · " + (names[current.status] || "本期已判断"), current.reason || "本期决定已写入模拟账本。"];
    if (!d.scheduled?.cut) return ["wait", "后台已启动 · 正在读取计划", "收到正式判断时间后会显示倒计时。"];
    if (now >= d.scheduled.cut) return ["ok", "后台运行中 · 正在判断是否挂单", "已到本期正式判断时间，正在等待本期决定写入账本。"];
    if (!samePeriod || !obs.at) return ["wait", "后台运行中 · 等待本期行情", "收到本期第一轮成功扫描后会显示目标价与判断依据。"];
    return ["ok", "后台运行中 · 盘前监测", "每 3 秒扫描一次行情，到正式判断时间再决定是否挂单。"];
  }
  function updateActivity() {
    if (!visible || document.hidden) return;
    // Count from the server's own clock, including when the last snapshot gets stuck.
    const elapsed = latest ? (performance.now() - clockOrigin) / 1000 : 0;
    const now = latest ? Math.floor(latest.as_of + elapsed) : null;
    const [tone, title, detail] = activityState(latest, now, Boolean(failure) || elapsed > 45, quote);
    if (activity.dataset.tone !== tone) activity.dataset.tone = tone;
    const schedule = latest?.scheduled;
    const cut = schedule?.cut;
    const beat = latest?.heartbeat;
    const left = cut ? Math.max(0, cut - now) : 0;
    let countdown = "等待服务器时间";
    if (cut) {
      if (tone === "error") countdown = "上次收到的判断时间";
      else if (latest.rounds.some(r => r.day === schedule.day)) countdown = "本期决定已记录";
      else if (left === 0) countdown = "已到正式判断时间";
      else countdown = "还有 " + Math.floor(left / 3600) + " 小时 " + Math.floor(left / 60) % 60 + " 分 " + left % 60 + " 秒";
    }
    const values = {
      state:title, "state-detail":detail, heartbeat:when(beat),
      "heartbeat-age":beat && beat <= now + 2 ? age(now - beat) : "尚未确认",
      scan:when(quote?.at), "scan-detail":quote?.at ? age(now - quote.at) + " · " + quote.quoted + "/" + quote.total + " 个目标有双边报价" : "等待首次扫描",
      cut:when(cut), countdown
    };
    for (const [key, value] of Object.entries(values)) {
      if (fields[key].textContent !== value) fields[key].textContent = value;
    }
  }
  function render() {
    if (!latest) {
      root.replaceChildren(element("p", failure ? "模拟账本暂不可用。" : "正在读取模拟账本…", "subtle"));
      return;
    }
    const d = latest, observation = d.observation || {};
    const page = document.createDocumentFragment();
    const group = element("div", null, "tail-accounts");
    for (const a of d.accounts) {
      const card = element("article", null, "tail-card");
      card.append(element("h3", a.label),element("span", "已实现净盈亏"),element("strong", cash(a.realized)));
      card.append(element("p", "可用 " + cash(a.available) + " · 挂单预留 " + cash(a.reserve) + " · 持仓成本 " + cash(a.open_cost)));
      card.append(element("p", "估算净值 " + cash(a.equity) + " · 入场 " + a.entries + " 期 · 结算 " + a.settled + " 期"));
      group.append(card);
    }
    page.append(group);
    const title = observation.day && observation.day !== d.scheduled?.day ? "上一期观察记录" : observation.formal ? "正式观察结果" : "盘前观察";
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
      if (d.strategy !== "TAIL_R1_DAILY_PAPER_V1" || d.mode !== "PAPER_ONLY" || !Number.isFinite(d.as_of) ||
          !Array.isArray(d.rounds) || !d.accounts?.length || !Array.isArray(d.prints) || !d.coverage) throw new Error("资料不符");
      if (!latest || d.as_of !== latest.as_of) clockOrigin = performance.now();
      latest = d; failure = "";
    } catch {
      failure = "尾部策略服务暂不可用，正在重试。";
    } finally {
      clearTimeout(timeout);
      request = null;
      if (visible) { updateActivity(); render(); }
    }
  }
  window.TailPaper = {setVisible(value) {
    visible = value;
    window.TailIntraday.setVisible(value);
    quotes.setVisible(value);
    window.TailLive?.setVisible(value);
    window.TailMonthly?.setVisible(value);
    clearInterval(pollTimer);
    clearInterval(clockTimer);
    if (visible) {
      updateActivity(); render(); load();
      pollTimer = setInterval(load, 15000);
      clockTimer = setInterval(updateActivity, 1000);
    }
  }};
  refresh.addEventListener("click",load);
  document.addEventListener("visibilitychange",() => { if (!document.hidden) { updateActivity(); load(); } });
})();
