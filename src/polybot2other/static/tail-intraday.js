(() => {
  "use strict";
  const statusId = "TAIL_R1_DAILY_5M_PAPER_V1";
  const clock = new Intl.DateTimeFormat("zh-CN", {timeZone:"Asia/Shanghai", hour:"2-digit", minute:"2-digit", second:"2-digit", hour12:false});
  const when = value => value == null ? "—" : clock.format(new Date(value * 1000));
  const dateTime = new Intl.DateTimeFormat("zh-CN", {timeZone:"Asia/Shanghai", month:"2-digit", day:"2-digit", hour:"2-digit", minute:"2-digit", hourCycle:"h23"});
  const slotTime = cut => dateTime.format(cut * 1000);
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
      for (const v of r) {
        const td=tr.insertCell();
        if (v instanceof Node) td.append(v);
        else td.textContent=v;
      }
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
  const inspection=section("逐档判断",true);
  const controls=el("div",null,"tail-screen-controls");
  const previous=el("button","上一轮"), next=el("button","下一轮"), latest=el("button","回到最新");
  const detailTime=el("strong"), detailBody=el("div");
  controls.append(detailTime,previous,next,latest);
  [previous,next,latest].forEach(button=>{button.type="button";});
  inspection.append(controls,detailBody);
  const periods=section("同一到期日与原版对照",true), decisions=section("最近各轮判断",true), orders=section("模拟挂单与成交");
  let lastLedger, pinned=null, active=false, request=null, shown=null, previousDecisions;
  function showRound(r) {
    previous.disabled=r?.previous_cut==null;
    next.disabled=r?.next_cut==null;
    latest.disabled=pinned==null;
    const unchanged=r && shown && r.cut===shown.cut && r.status===shown.status &&
      r.reason===shown.reason && r.placed_ms===shown.placed_ms && r.selection_policy===shown.selection_policy;
    shown=r;
    if (unchanged) return;
    detailTime.textContent=r ? slotTime(r.cut)+"（北京）" : "等待判断";
    if (!r) {detailBody.replaceChildren();return;}
    if (!Array.isArray(r.strikes) || r.selection_policy!=="all_strikes_v1") {
      const message = r.status==="MISSED" ? "该轮缺少行情，未完成判断。" :
        "旧规则未保存逐档记录。" + (r.chosen ? "当时选看 "+usd(r.chosen.strike)+"，参考价 "+cents(r.chosen.mid)+"。" : "");
      detailBody.replaceChildren(el("p",message+(r.reason?" "+r.reason:""),"subtle"));return;
    }
    const band=r.strikes.filter(x=>x.mid!=null && x.mid>=.03 && x.mid<=.07).length;
    const eligible=r.strikes.filter(x=>x.rank).length;
    const summary=el("p","检查 "+r.strikes.length+" 档 · 参考价在 3～7¢ 内 "+band+" 档 · 符合条件 "+eligible+" 档 · "+
      (r.placed_ms!=null?"已为 "+usd(r.chosen.strike)+" 发出模拟挂单":"本轮未挂单"+(r.reason?" · "+r.reason:"")));
    const delta=x=>x==null?"—":(x>0?"+":"")+num(x,2);
    const rows=r.strikes.map(x=>{
      let result=x.screen_reason;
      if (x.rank===1) result=r.placed_ms!=null?"第 1 名 · 已发模拟挂单":"第 1 名 · 本轮未挂单";
      else if (x.rank>1) result="第 "+x.rank+" 名 · 本轮只选一档";
      return [usd(x.strike),cents(x.mid),cents(x.bid),cents(x.ask),x.hits+"/"+r.samples+"（"+num(x.probability*100,2)+"%）",
        delta(x.mid_edge_pp),delta(x.bid_edge_pp),result];
    });
    detailBody.replaceChildren(summary,table(["BTC 目标价","参考中间价","可挂买价","卖一价","历史命中",
      "高出参考价（百分点）","高出挂买价（百分点）","判断结果"],rows,"没有可判断的目标"),
      el("p","两项优势都须达到 3 个百分点。达标后优先选参考价优势最大的一档，挂单后还要等公开成交消化前方排队份额。","subtle"));
  }
  function showLatest() {
    if (pinned!=null || !lastLedger) return;
    const [r,older]=lastLedger.decisions, v=lastLedger.observation;
    showRound(r ? {...(v?.cut===r.cut?v:{}),...r,previous_cut:older?.cut,next_cut:null} : null);
  }
  async function selectRound(cut) {
    request?.abort();
    request=null;
    pinned=cut;
    if (cut==null) {showLatest();return;}
    if (!active || document.hidden) return;
    const ctrl=new AbortController();
    request=ctrl;
    const timeout=setTimeout(()=>ctrl.abort(),6500);
    previous.disabled=next.disabled=true; latest.disabled=false;
    detailTime.textContent=slotTime(cut)+"（北京）";
    detailBody.replaceChildren(el("p","正在读取该轮记录…","subtle"));
    shown=null;
    try {
      const response=await fetch("/api/tail-r1/intraday/decision?cut="+encodeURIComponent(cut),{cache:"no-store",signal:ctrl.signal});
      if (!response.ok) throw Error();
      const data=await response.json();
      if (data.cut!==cut || data.strategy!==statusId || data.mode!=="PAPER_ONLY") throw Error();
      if (request===ctrl) showRound(data);
    } catch {
      if (request===ctrl) detailBody.replaceChildren(el("p","该轮记录暂时读不到，可点击「刷新模拟记录」重试。","subtle"));
    } finally {
      clearTimeout(timeout);
      if (request===ctrl) request=null;
    }
  }
  previous.onclick=()=>{if (shown?.previous_cut!=null) selectRound(shown.previous_cut);};
  next.onclick=()=>{if (shown?.next_cut!=null) selectRound(shown.next_cut);};
  latest.onclick=()=>selectRound(null);
  function pnl(p, k) {
    if (!p || p.judged===false) return "尚无有效判断";
    return usd(p[k])+(p.final ? "" : "（待结清）");
  }
  function render(d) {
    lastLedger=d;
    if (pinned==null) showLatest();
    else if (!shown && !request && active && !document.hidden) selectRound(pinned);
    else if (shown && shown.next_cut==null) {
      const newer=d.decisions.filter(r=>r.cut>shown.cut).at(-1);
      if (newer && d.decisions.some(r=>r.cut===shown.cut)) {shown.next_cut=newer.cut;next.disabled=false;}
    }
    const last=d.decisions[0], n=d.coverage;
    const down=!d.heartbeat || d.as_of-d.heartbeat>90;
    const pending=d.as_of%300<90 && (!last || last.cut<Math.floor(d.as_of/300)*300) && d.as_of>=d.first_slot;
    info.textContent=(down?"后台心跳延迟":pending?"本轮正在读取行情":"运行中")+" · "+(last?"上轮 "+when(last.cut)+" "+(cn[last.status] || last.status)+(last.reason?" · "+last.reason:""):"等待第一次正式判断")+" · 下轮 "+when(d.next_scan)+"（北京）";
    if (d.feed?.ok===false) info.textContent+=" · "+d.feed.message;
    note.textContent="已正式判断 "+n.checks+" 轮 · 缺行情 "+n.missed+" 轮 · 模拟挂单 "+n.orders+" 笔 · 实际模拟买到 "+n.fills+" 笔。同一纽约到期日共用 $5 买入额度。";
    if (d.all_strikes_since) note.textContent+=" 自 "+slotTime(d.all_strikes_since)+"（北京）起逐档筛选并保存记录。";
    accounts.replaceChildren(...d.accounts.map(a=>{
      const box=el("article",null,"tail-card");
      box.append(el("h3",a.label),el("span","已实现净盈亏"),el("strong",usd(a.realized)),el("p","可用 "+usd(a.available)+" · 挂单预留 "+usd(a.reserve)+" · 持仓成本 "+usd(a.open_cost)));
      return box;
    }));
    if (d.direct) {
      const a=d.direct, card=el("article",null,"tail-card");
      card.append(el("h3","按卖价买入 · 持有至结算"),el("span","已实现净盈亏"),el("strong",usd(a.realized)),
        el("p","可用 "+usd(a.available)+" · 持仓成本 "+usd(a.open_cost)),
        el("p","独立模拟本金 $1,000，每个到期日最多 $5。按同一信号检查卖盘，等待至少 1 秒，再按实际可见深度和手续费判断。","subtle"),
        el("p",(d.direct_since?"自 "+slotTime(d.direct_since)+"（北京）起 · ":"")+"符合原信号 "+a.checks+" 轮 · 买入 "+a.fills+" 笔 · 已结算 "+a.closed+" 笔"),
        el("p",a.last ? slotTime(a.last.cut)+" · "+a.last.reason : "等待首个符合原筛选条件的新信号。","subtle"));
      if (a.entries?.length) card.append(table(["时间（北京）","目标价","含费支出","手续费","结算盈亏"],a.entries.map(r=>
        [slotTime(r.cut),usd(r.strike),usd(r.spent/d.scale),"$"+num(r.fee/d.scale,5),
         r.proceeds==null?"待结算":usd((r.proceeds-r.spent)/d.scale)])));
      accounts.append(card);
    }
    periods.replaceChildren(table(["到期日（纽约）","本版判断轮数","持有至结算 · 本版 / 原版","翻倍收本 · 本版 / 原版","对照情况"],
      d.periods.map(p=>[p.day,p.checks,pnl(p.fast,"hold")+" / "+pnl(p.baseline,"hold"),pnl(p.fast,"recover")+" / "+pnl(p.baseline,"recover"),p.comparison]),"第一次判断后显示本期对照。"));
    if (!d.baseline_at || d.as_of-d.baseline_at>180) periods.append(el("p","原版记录待同步，当前显示上次取得的数据。","subtle"));
    const decisionKey=JSON.stringify(d.decisions);
    if (decisionKey!==previousDecisions) {
      previousDecisions=decisionKey;
      decisions.replaceChildren(table(["判断时间（北京）","目标价","当时的看跌参考价","相同剩余时长的历史频率","决定与原因","详情"],
      d.decisions.map(r=>{
        const button=el("button","查看该轮");button.type="button";
        button.onclick=()=>{inspection.parentElement.open=true;selectRound(r.cut);inspection.scrollIntoView({block:"nearest"});};
        return [slotTime(r.cut),usd(r.strike),cents(r.mid),r.hits==null?"—":r.hits+"/"+r.samples+"（"+num(r.hits*100/r.samples,1)+"%）",
          (cn[r.status] || r.status)+(r.reason?" · "+r.reason:""),button];
      }),"首轮正式判断后显示价格、历史频率与挂单或跳过的原因。"));
    }
    orders.replaceChildren(table(["挂单时间（北京）","目标价","买入限价","买到份额","状态","官方兑付 / 份"],
      d.orders.map(r=>[when(r.placed_ms/1000),usd(r.strike),cents(r.px/d.scale),num(r.filled/d.scale),cn[r.status] || r.status,cents(r.payout==null?null:r.payout/d.scale)]),"尚无模拟挂单。"));
  }
  const ledger=poll("/api/tail-r1/intraday",statusId,10000,render,()=>{info.textContent="暂时读不到模拟判断记录，正在重试。";});
  document.getElementById("tail-intraday-refresh").addEventListener("click",()=>{ledger.read(); quotes.read();});
  window.TailIntraday={watchQuotes,setVisible(value){
    active=value;
    if (!active) {request?.abort();request=null;}
    quotes.setVisible(value); ledger.setVisible(value);
  }};
})();
