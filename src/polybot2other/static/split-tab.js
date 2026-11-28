(() => {
  const arms = {
    split: {name: "双边拆分挂卖", rule: "开盘前按本场额度拆出等量涨、跌份额，各挂 80¢ 卖出。排在前面的卖单消化后才计成交，剩余份额等官方结算。"},
    direction: {name: "BTC 自主方向", rule: "比较本场官方开盘价与 BTC 最新参考价，按同等剩余时间的历史波动估算涨跌概率。保守概率比含费买价高出至少 3 个百分点才考虑买入，每场最多一次。"},
  };
  const actionNames = {
    SPLIT: "拆分", POST: "挂出卖单", SIGNAL: "收到公开卖出", BUY: "模拟买入",
    CANCEL: "撤回挂单", SELL: "模拟卖出", SKIP: "跳过", RESET: "重置排队", SETTLE: "官方结算",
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
  const armName = arm => arms[arm]?.name || (arm === "copy" ? "旧跟单组" : "—");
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
    const ready = h.ok === true && [h.heartbeat_ms, h.books_ms, h.tape_ms, h.reference_ms].every(fresh);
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
      for (const id of ["research", "settlements", "positions", "fills", "direction-last", "directions", "decisions", "archive-positions", "archive-recent", "archive-settlements"]) {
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
      metric("最近读取公开成交", age(h.tape_ms)), metric("BTC 参考价源时间", age(h.reference_ms)),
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
      if (Number.isFinite(account.risk_from_start)) {
        const caption = "自北京时间 " + time(account.risk_from_start * 1000) + " 开盘的市场起";
        const rule = id === "split"
          ? "一侧售完后，如果剩余买盘足以回收本金，就先撤单，再按下一份新鲜盘口扣费卖出所需份额。"
          : "按可用现金、保守胜率和含费买价计算四分之一凯利仓位，受本场额度限制。";
        card.append(el("p", caption + "，" + rule, "split-rule"),
          el("p", "自该时点累计已结 " + number(account.risk_settled) + " 场 · 净盈亏 "
            + (account.risk_settled ? money(account.risk_pnl, true) : "待首场结算"), "split-rule"));
      }
      if (Number.isFinite(account.calibration_from_start)) {
        const since = "自北京时间 " + time(account.calibration_from_start * 1000) + " 开盘起，";
        const rule = id === "split"
          ? "亏损后按已结算资金占起始资金的比例缩小拆仓金额。低于最低挂单份额时只观察。"
          : "用同方向、同买价档的可成交信号复核模型胜率。被筛掉的首个合格信号继续跟踪官方结果。";
        card.append(el("p", since + rule, "split-rule"),
          el("p", "本次调整后已结 " + number(account.calibration_settled) + " 场 · 净盈亏 "
            + (account.calibration_settled ? money(account.calibration_pnl, true) : "待首场结算"), "split-rule"));
        if (id === "split" && Number.isFinite(account.current_split_budget)) {
          card.append(el("p", "按当前已结算资金，新场拟拆 " + money(account.current_split_budget)
            + "，可拆出涨、跌各 " + number(account.current_split_budget) + " 份。", "split-rule"));
        }
      }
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
      data.accounts.filter(a => arms[a.id]), a => [
        armName(a.id), number(a.settled_events), pnl(a.settled_pnl),
        a.settled_events === 0 ? "暂无结算样本" : money(a.settled_drawdown),
        money(a.fees, false, 4), money(a.rebates),
        a.id === "split" ? "跳过拆分 " + number(a.skipped) + " 场 · 拆后整场未卖出 " + number(a.unfilled_events) + " 场"
          : "最近判断为跳过 " + number(a.skipped) + " 场",
      ], "等待读取两个账户的结算统计。");
    settlements("settlements", (data.settlements || []).filter(r => arms[r.arm]),
      Array.isArray(data.settlements) ? "尚无整场结算记录。" : "等待读取逐场结算明细。");
  }

  function settlements(id, rows, empty) {
    table(id, ["结算时间（北京）", "模拟账户", "市场（北京）", "本场额度", "模拟成交笔数", "手续费", "整场净盈亏"],
      rows, r => [time(r.settled_ms), armName(r.arm), market(r.slug), money(r.budget_usd), number(r.fills),
        money(r.fees, false, 4), pnl(r.pnl)], empty);
  }

  function positions(id, rows, empty) {
    table(id, ["模拟账户", "市场（北京）", "本场额度", "方向", "份额", "持仓成本", "买一", "持仓估值", "浮动盈亏"],
      rows, r => [armName(r.arm), market(r.slug), money(r.budget_usd), direction(r.outcome), number(r.shares),
        money(r.basis), price(r.bid), money(r.value), pnl(r.unrealized)], empty);
  }

  function directions(rows) {
    const pct = p => Number.isFinite(p) ? number(100 * p) + "%" : "—";
    const gap = p => Number.isFinite(p) ? (p > 0 ? "+" : "") + number(100 * p) + " 个百分点" : "—";
    const label = r => r.action === "BUY" ? "模拟买" + direction(r.side) : r.action === "SKIP" ? "跳过" : "等待";
    const calibration = r => {
      if (!Number.isFinite(r.calibration_samples)) return "—";
      const lo = r.calibration_price_band * 25;
      const sample = lo + "–<" + (lo + 25) + "¢ · " + number(r.calibration_wins) + "/" + number(r.calibration_samples) + " 胜";
      if (r.calibration_samples === 0) return sample + " · 暂无同档样本";
      return sample + (r.calibration_bound_kind === "lower" ? " · 下限 " : " · 样本少，上限 ") + pct(r.calibration_bound);
    };
    const first = rows[0], note = byId("direction-last");
    if (first) note.replaceChildren(market(first.slug), " · ", el("strong", label(first)), " · " + (first.reason || "等待决策依据"));
    else note.textContent = "尚无自主方向判断。等待本场开盘价、最新参考价及盘口。";
    table("directions", ["判断时间（北京）", "市场（北京）", "结果", "评估方向", "原因", "开盘目标价", "BTC 参考价",
      "参考时间（北京）", "剩余秒数", "历史样本", "模型估计胜率", "模型保守下限", "卖一", "含费可成交价", "入场优势", "可成交信号校准", "本场上限", "本次风险预算"],
      rows, r => [time(r.at_ms), market(r.slug), label(r), direction(r.side), el("span", r.reason || "—", "split-evidence"),
        money(r.target_price), money(r.reference_price), time(r.reference_ms), number(r.seconds_left), number(r.samples),
        pct(r.probability), pct(r.lower_bound), price(r.ask), price(r.all_in_price), gap(r.edge), calibration(r), money(r.budget_usd), money(r.risk_budget_usd)], "暂无各场判断明细。");
  }

  function archive(data) {
    const a = data?.account, stats = byId("archive-account");
    if (a) stats.replaceChildren(metric("可用现金", money(a.cash)), metric("已实现盈亏", pnl(a.realized)),
      metric("浮动盈亏", pnl(a.unrealized)), metric("剩余持仓成本", money(a.exposure)));
    else stats.replaceChildren(metric("归档账本", "暂无旧组账户数据"));
    positions("archive-positions", data?.positions || [], a ? "旧组当前没有持仓。" : "未取得归档持仓记录。");
    table("archive-recent", ["时间（北京）", "市场（北京）", "动作", "方向", "价格", "份额", "含费金额", "依据"],
      data?.recent || [], r => [time(r.at_ms), market(r.slug), actionNames[r.action] || r.action || "—",
        direction(r.side), price(r.price), number(r.shares), money(r.amount), detail(r)], "暂无归档成交与判断记录。");
    settlements("archive-settlements", data?.settlements || [], "暂无归档结算记录。");
  }

  function render(data) {
    health(data);
    accountCards(data.accounts);
    research(data);
    positions("positions", data.positions.filter(r => arms[r.arm]), "两个模拟账户当前都没有持仓。");
    directions([...(data.direction_decisions || [])].sort((a, b) => b.at_ms - a.at_ms));
    archive(data.archive);
    const recent = data.recent.filter(r => arms[r.arm]).sort((a, b) => b.at_ms - a.at_ms);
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
      if (data.mode !== "PAPER_ONLY" || data.strategy_id !== "ARCSINE_SPLIT_PAPER_V2" ||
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
