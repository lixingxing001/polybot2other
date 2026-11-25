(() => {
  "use strict";
  const root = document.getElementById("tail-month-content");
  if (!root) return;
  const expanded = new Set();
  const money = new Intl.NumberFormat("en-US", {style:"currency", currency:"USD"});
  const clock = new Intl.DateTimeFormat("zh-CN", {timeZone:"Asia/Shanghai", month:"2-digit",
    day:"2-digit", hour:"2-digit", minute:"2-digit", second:"2-digit", hour12:false});
  const armName = {single:"买一档", split:"分档买"};
  const orderNames = {QUEUED:"排队中", CONFIRMING:"核对成交", FILLED:"已买足", EXPIRED:"挂单到期"};
  let visible = false, timer, request, last;
  const usd = v => Number.isFinite(v) ? money.format(v) : "等新盘口";
  const at = t => t ? clock.format(new Date(t * 1000)) : "—";
  const cents = v => Number.isFinite(v) ? Number((v*100).toFixed(2)) + "¢" : "—";
  function el(tag, text) {
    const result = document.createElement(tag);
    if (text != null) result.textContent = text;
    return result;
  }
  function table(headers, rows, empty) {
    if (!rows.length) return el("p", empty);
    const wrap = el("div"), tab = el("table");
    wrap.className = "table-wrap";
    const head = tab.createTHead().insertRow();
    headers.forEach(h => head.append(el("th", h)));
    const body = tab.createTBody();
    for (const row of rows) {
      const tr = body.insertRow();
      row.forEach(v => tr.insertCell().append(v instanceof Node ? v : document.createTextNode(v ?? "—")));
    }
    wrap.append(tab);
    return wrap;
  }
  function details(label, child) {
    const box = el("details");
    box.open = expanded.has(label);
    box.append(el("summary",label), child);
    box.addEventListener("toggle", () => {
      if (box.isConnected) { if (box.open) expanded.add(label); else expanded.delete(label); }
    });
    return box;
  }
  function market(event, r) {
    const a = el("a", usd(r.strike));
    a.href = "https://polymarket.com/event/" + encodeURIComponent(event) + "/" + encodeURIComponent(r.slug);
    a.target = "_blank"; a.rel = "noopener noreferrer";
    return a;
  }
  function render(d, failed) {
    const page = document.createDocumentFragment(), o = d?.observation;
    const age = d ? Date.now()/1000 - (d.heartbeat || 0) : Infinity;
    const stale = failed || age > 180 || age < -60;
    const status = el("p", stale ? "月度服务连接中断，正在重试" : d.feed?.ok === false
      ? "公开行情暂不可用 · " + d.feed.message : d.feed?.ok == null
      ? "正在准备合约和历史行情" : o?.decision || "等待首次扫描");
    status.setAttribute("role","status");
    if (stale || d?.feed?.ok === false || o?.quote_errors) status.dataset.state = "error";
    page.append(status);
    if (!d) { root.replaceChildren(page); return; }
    const meta = el("p", "北京时间 · 心跳 " + at(d.heartbeat) + " · 最近扫描 " + at(o?.recorded)
        + " · 下次扫描 " + at(d.next_scan));
    meta.className = "subtle"; page.append(meta);
    if (o?.spot) page.append(el("p", o.month + " · BTC " + usd(o.spot) + " · 距到期约 " + o.hours +
      " 小时 · " + o.samples + " 个互不重叠的历史区间" + (o.quote_errors ? " · " + o.quote_errors + " 档盘口暂不可核验" : "")));
    const c = d.coverage;
    page.append(el("p", "已扫描 " + c.scans + " 次 · 已挂单 " + c.baskets + " 组 · 有成交 " +
      c.filled_baskets + " 组 · 有成交并已结算的月份 " + c.months_with_settlements + " 个"));
    page.append(table(["入场方式","卖出方式","模拟净值","已实现净收益","最大回撤","持仓成本","挂单预留","已付卖出费","成交 / 已结算档数"],
      d.accounts.map(a => [armName[a.arm], a.label, usd(a.equity), usd(a.realized), usd(a.drawdown), usd(a.open_cost),
        usd(a.reserve), usd(a.fees), a.entries + " / " + a.settled]), "等待账本"));
    page.append(details("各档触价机会", table(["BTC 目标","挂买 / 卖价","历史触价次数","历史频率","本次判断"],
      (o?.rows || []).map(r => [market(o.event, r),cents(r.bid) + " / " + cents(r.ask), r.hits + " / " + r.samples,
        Number.isFinite(r.prob) ? (100*r.prob).toFixed(1)+"%" : "—", r.reason]), "暂未取得符合官方规则的档位")));
    page.append(details("扫描记录", table(["北京时间","合约月份","符合价格和概率的档数","决定"],
      d.decisions.map(r => [at(r.at),r.month,r.qualified,r.reason]), "等待第一次判断")));
    page.append(details("各月份已实现净收益", table(["合约月份","单档持有","单档先回本","分档持有","分档先回本"],
      d.months.map(m => [m.month,usd(m.single.hold),usd(m.single.recover),usd(m.split.hold),usd(m.split.recover)]),
      "等待首次月度观察")));
    const scale = d.scale;
    page.append(details("模拟挂单与持仓", table(["挂单时间","入场方式","目标","挂买价","该档预算","买入份额","入场状态","回本组卖出份额","卖出手续费","官方兑付 / 份"],
      d.positions.map(r => [at(r.placed_ms/1000),armName[r.arm],market(r.event,r),cents(r.px/scale),usd(r.budget/scale),
        (r.filled/scale).toFixed(2),r.issue || orderNames[r.status] || r.status,(r.recovered_qty/scale).toFixed(2),
        usd(r.exit_fee/scale),r.payout == null ? "—" : cents(r.payout/scale)]), "尚无模拟挂单")));
    const rules = el("p", "每 15 分钟检查纽约本月 BTC 下跌触价合约。挂买价 1～10¢、买卖差价最多 2¢，历史触价频率须高出卖价至少 3 个百分点。每天首次达标时，两组各用同一笔 $5 预算，分档组最多买三档。任一组买过的档位退出后续对照。每组当月累计成交成本加挂单预留上限 $30。四个模拟钱包各从 $1,000 开始。");
    page.append(details("模拟规则",rules));
    root.replaceChildren(page);
  }
  async function load() {
    if (!visible || document.hidden || request) return;
    const ctl = new AbortController(); request = ctl;
    const timeout = setTimeout(() => ctl.abort(),6500);
    try {
      const res = await fetch("/api/tail-r1/monthly", {signal:ctl.signal,cache:"no-store"});
      if (!res.ok) throw Error();
      const d = await res.json();
      if (d.strategy !== "TAIL_R1_MONTHLY_TOUCH_PAPER_V1" || d.mode !== "PAPER_ONLY" || d.accounts?.length !== 4) throw Error();
      last = d; if (visible) render(d,false);
    } catch { if (visible) render(last,true); }
    finally { clearTimeout(timeout); request = undefined; }
  }
  window.TailMonthly = {setVisible(value) {
    visible = value; clearInterval(timer);
    if (value) { load(); timer = setInterval(load,15000); }
  }};
  document.getElementById("tail-month-refresh").addEventListener("click",load);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
})();
