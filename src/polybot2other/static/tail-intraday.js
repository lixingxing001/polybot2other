(() => {
  "use strict";
  const statusId = "TAIL_R1_DAILY_5M_PAPER_V1";
  const clock = new Intl.DateTimeFormat("zh-CN", {timeZone:"Asia/Shanghai", hour:"2-digit", minute:"2-digit", second:"2-digit", hour12:false});
  const when = value => value == null ? "—" : clock.format(new Date(value * 1000));
  const num = (x, digits = 2) => x == null ? "—" : Number(x).toLocaleString("zh-CN", {maximumFractionDigits:digits});
  const usd = x => x == null ? "—" : "$" + num(x);
  const cents = x => x == null ? "—" : num(100*x) + "¢";
  const cn = {SKIPPED:"本轮跳过", MISSED:"缺行情，未判断", QUEUED:"挂单排队", CONFIRMING:"核对成交", FILLED:"已买到", EXPIRED:"挂单到期"};
  function el(tag, text, cls) {
    const n = document.createElement(tag);
    if (text != null) n.textContent = text;
    if (cls) n.className = cls;
    return n;
  }
  function table(headings, rows, empty) {
    if (!rows.length) return el("p",empty,"subtle");
    const wrap=el("div",null,"table-wrap"), t=el("table"), head=t.createTHead().insertRow();
    headings.forEach(h=>head.append(el("th",h)));
    const body=t.createTBody();
    for (const r of rows) {
      const tr=body.insertRow();
      for (const v of r) tr.insertCell().textContent=v;
    }
    wrap.append(t);
    return wrap;
  }
  function poll(path, strategy, ms, receive, fail) {
    let active=false, timer, controller;
    async function read() {
      if (!active || document.hidden || controller) return;
      const c=new AbortController();
      controller=c;
      const timeout=setTimeout(()=>c.abort(),6000);
      try {
        const response=await fetch(path,{cache:"no-store",signal:c.signal});
        if (!response.ok) throw Error();
        const d=await response.json();
        if (d.strategy!==strategy || d.mode!=="PAPER_ONLY" || !Number.isFinite(d.as_of)) throw Error();
        if (active && !c.signal.aborted) receive(d);
      } catch {
        if (active) fail();
      } finally {
        clearTimeout(timeout);
        controller=null;
      }
    }
    document.addEventListener("visibilitychange",read);
    return {read,setVisible(value){
      active=value;
      clearInterval(timer);
      if (active) { read(); timer=setInterval(read,ms); }
      else controller?.abort();
    }};
  }
  function watchQuotes(id,path,strategy,onQuote) {
    const box=document.getElementById(id), status=el("p","正在连接三秒行情…"), details=el("details"), body=el("div");
    status.setAttribute("role","status");
    details.append(el("summary","实时买卖报价"),body);
    box.replaceChildren(status,details);
    let last;
    function draw(q) {
      const age=q.at==null?Infinity:q.as_of-q.at;
      if (!q.ok || age>12) {
        status.textContent="三秒行情暂未更新 · "+(q.message || "等待新的公开盘口")+(q.at ? " · 上次成功 "+when(q.at) : "");
        status.dataset.state="error";
      } else {
        status.dataset.state="ok";
        status.textContent="行情每 3 秒扫描 · 最近成功 "+when(q.at)+"（北京） · 纽约到期 "+q.day+" · BTC "+usd(q.spot)+" · "+q.quoted+"/"+q.total+" 个目标有双边报价";
      }
      if (q.rows && (details.open || !last || last.event!==q.event)) {
        body.replaceChildren(table(["目标价","买一","卖一","盘口来源时间（北京）"], q.rows.map(r=>[usd(r.strike),cents(r.bid),cents(r.ask),when(r.source_at)]),"等待本期报价"));
      } else if (!q.rows) body.replaceChildren(el("p","等待本期报价"));
      last=q;
      onQuote?.(q);
    }
    details.addEventListener("toggle",()=>{if(details.open && last) draw(last);});
    return poll(path,strategy,3000,draw,()=>draw({...last,ok:false,message:"页面暂时连不上行情服务"}));
  }
  const quotes=watchQuotes("tail-intraday-quotes","/api/tail-r1/intraday/quotes",statusId);
  const content=document.getElementById("tail-intraday-content");
  const info=el("p"), note=el("p",null,"subtle"), accounts=el("div",null,"tail-accounts");
  info.setAttribute("role","status");
  function section(title, open=false) {
    const details=el("details"), body=el("div");
    details.append(el("summary",title),body);
    details.open=open;
    content.append(details);
    return body;
  }
  content.replaceChildren(info,note,accounts);
  const periods=section("同一到期日与原版对照",true), decisions=section("最近各轮判断",true), orders=section("模拟挂单与成交");
  function pnl(p, k) {
    if (!p || p.judged===false) return "尚无有效判断";
    return usd(p[k])+(p.final ? "" : "（待结清）");
  }
  function render(d) {
    const last=d.decisions[0], n=d.coverage;
    const down=!d.heartbeat || d.as_of-d.heartbeat>90;
    const pending=d.as_of%300<90 && (!last || last.cut<Math.floor(d.as_of/300)*300) && d.as_of>=d.first_slot;
    info.textContent=(down?"后台心跳延迟":pending?"本轮正在读取行情":"运行中")+" · "+(last?"上轮 "+when(last.cut)+" "+(cn[last.status] || last.status)+" · "+last.reason:"等待第一次正式判断")+" · 下轮 "+when(d.next_scan)+"（北京）";
    if (d.feed?.ok===false) info.textContent+=" · "+d.feed.message;
    note.textContent="已正式判断 "+n.checks+" 轮 · 缺行情 "+n.missed+" 轮 · 模拟挂单 "+n.orders+" 笔 · 实际模拟买到 "+n.fills+" 笔。同一纽约到期日共用 $5 买入额度。";
    accounts.replaceChildren(...d.accounts.map(a=>{
      const box=el("article",null,"tail-card");
      box.append(el("h3",a.label),el("span","已实现净盈亏"),el("strong",usd(a.realized)),el("p","可用 "+usd(a.available)+" · 挂单预留 "+usd(a.reserve)+" · 持仓成本 "+usd(a.open_cost)));
      return box;
    }));
    periods.replaceChildren(table(["到期日（纽约）","本版判断轮数","持有至结算 · 本版 / 原版","翻倍收本 · 本版 / 原版","对照情况"],
      d.periods.map(p=>[p.day,p.checks,pnl(p.fast,"hold")+" / "+pnl(p.baseline,"hold"),pnl(p.fast,"recover")+" / "+pnl(p.baseline,"recover"),p.comparison]),"第一次判断后显示本期对照。"));
    if (!d.baseline_at || d.as_of-d.baseline_at>180) periods.append(el("p","原版记录待同步，当前显示上次取得的数据。","subtle"));
    decisions.replaceChildren(table(["判断时间（北京）","目标价","当时的看跌参考价","相同剩余时长的历史频率","决定与原因"],
      d.decisions.map(r=>[when(r.cut),usd(r.strike),cents(r.mid),r.hits==null?"—":r.hits+"/"+r.samples+"（"+num(r.hits*100/r.samples,1)+"%）",(cn[r.status] || r.status)+" · "+r.reason]),"首轮正式判断后显示价格、历史频率与挂单或跳过的原因。"));
    orders.replaceChildren(table(["挂单时间（北京）","目标价","买入限价","买到份额","状态","官方兑付 / 份"],
      d.orders.map(r=>[when(r.placed_ms/1000),usd(r.strike),cents(r.px/d.scale),num(r.filled/d.scale),cn[r.status] || r.status,cents(r.payout==null?null:r.payout/d.scale)]),"尚无模拟挂单。"));
  }
  const ledger=poll("/api/tail-r1/intraday",statusId,10000,render,()=>{info.textContent="暂时读不到模拟判断记录，正在重试。";});
  document.getElementById("tail-intraday-refresh").addEventListener("click",()=>{ledger.read(); quotes.read();});
  window.TailIntraday={watchQuotes,setVisible(value){quotes.setVisible(value); ledger.setVisible(value);}};
})();
