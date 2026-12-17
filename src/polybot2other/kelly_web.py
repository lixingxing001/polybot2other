"""Independent, read-only Kelly Paper dashboard. Never imports a trading runner."""
from datetime import datetime, timedelta, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import json
import math
import socket
from urllib.parse import urlsplit


def _text(value):
    return escape(str(value), quote=True)


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _fmt(value, digits=2):
    return f"{value:,.{digits}f}" if _number(value) else "—"


def _money(value):
    return "$" + _fmt(value) if _number(value) else "—"


def _percent(value, *, fraction=True):
    return _fmt(value * (100 if fraction else 1)) + "%" if _number(value) else "—"


def _time(value):
    if not _number(value):
        return "—"
    try:
        return datetime.fromtimestamp(value, timezone(timedelta(hours=8))).strftime("%m-%d %H:%M:%S")
    except (OverflowError, ValueError, OSError):
        return "—"


def _dict(value):
    return value if isinstance(value, dict) else {}


def _signed_money(value):
    if not _number(value):
        return "—"
    cls = "positive" if value > 0 else "negative" if value < 0 else "muted"
    prefix = "+" if value > 0 else "−" if value < 0 else ""
    return f'<span class="{cls}">{prefix}${abs(value):,.2f}</span>'


def _metric(label, value, note=None):
    return (f'<div class="metric"><span>{_text(label)}</span><strong>{value}</strong>'
            + (f'<small>{_text(note)}</small>' if note else "") + '</div>')


def _pullback_shadow_panel(shadow):
    if not shadow:
        return ""
    comparable = shadow.get("comparable")
    has_pairs = _number(comparable) and comparable > 0
    rows = []
    for arm in shadow.get("rows") or []:
        if not isinstance(arm, dict):
            continue
        rows.append(
            f'<tr><th scope="row">{_text(arm.get("label") or "—")}</th>'
            f'<td>{_fmt(arm.get("settled_trades"), 0)}</td>'
            f'<td>{_percent(arm.get("win_rate"), fraction=False) if has_pairs else "—"}</td>'
            f'<td>{_signed_money(arm.get("realized_pnl")) if has_pairs else "—"}</td>'
            f'<td>{_money(arm.get("max_drawdown")) if has_pairs else "—"}</td></tr>'
        )
    latest = _dict(shadow.get("latest"))
    if latest:
        side = {"Up": "看涨", "Down": "看跌"}.get(latest.get("side"), "—")
        last = (f'<p class="caption">最近到价 {_time(latest.get("at"))}（北京）· {side}'
                f' · 首报保守概率 {_percent(latest.get("origin_p"))}'
                f' · 到价保守概率 {_percent(latest.get("p_conservative"))}'
                f' · 训练 {_fmt(latest.get("training_markets"), 0)} 场'
                f' · 前向验证 {_fmt(latest.get("validation_markets"), 0)} 场'
                f' · {_text(latest.get("reason") or "等待评估")}</p>')
    else:
        last = '<p class="caption">等待启动后的首次回调到价。</p>'
    cap = shadow.get("max_budget")
    budget = f"两组预算相同，单笔最高 {_money(cap)}，同时受页面设置的额度约束。" if _number(cap) else "两组预算相同。"
    note = ("胜率按各组已结成交计算。配对样本少时，盈亏差距仍待验证。"
            if has_pairs else "尚无已结配对样本，暂时无法判断重估效果。")
    return f'''<section class="panel" aria-label="到价重估对照"><div class="section-title">
      <h2>到价重估 · 前向模拟</h2><span class="muted">{_time(shadow.get("start_at"))} 开始（北京）</span></div>
      <p>首次出现可成交的回调盘口时，比较沿用首报概率和按到价行情重估两种做法。{budget}重估通过前向验证后开始配对。</p>
      <div class="probability-grid comparison-counts">
      {_metric("回调到价场次", _fmt(shadow.get("candidates"), 0))}
      {_metric("已获官方结果", _fmt(shadow.get("labeled"), 0))}
      {_metric("同额已结配对", _fmt(comparable, 0), "两组均有成交或跳过的依据")}
      {_metric("缺少成交证据", _fmt(shadow.get("no_evidence"), 0), "从配对结果中排除")}</div>
      <div class="table-scroll" role="region" tabindex="0" aria-label="到价重估配对结果，可横向滚动">
      <table><thead><tr><th>入场规则</th><th>已结成交</th><th>胜率</th><th>扣费净盈亏</th><th>最大已实现回撤</th></tr></thead>
      <tbody>{''.join(rows) or '<tr><td colspan="5">等待两组模拟账本</td></tr>'}</tbody></table></div>
      <p class="caption">{note}</p>{last}</section>'''


STATE_NAMES = {
    "observing": "采样观察中", "learning": "概率验证中", "collecting": "采样观察中",
    "waiting_data": "等待有效行情", "waiting_start": "等待实验开始", "ready": "正在评估机会",
    "running": "正在运行", "stopped": "服务已停止", "halted": "新增风险已暂停",
    "probability_wait": "概率证据不足", "PROBABILITY_WAIT": "概率证据不足",
    "probability_learning": "概率采样与验证中", "paper_active": "正在评估 Paper 入场",
    "execution_blocked": "执行受阻 · 查看账户诊断",
}


def fragment(data):
    """Render one snapshot server-side, keeping every externally supplied value escaped."""
    model = _dict(data.get("model"))
    policy = _dict(model.get("policy"))
    opportunity = _dict(data.get("latest_opportunity"))
    prediction = _dict(opportunity.get("probability")) or _dict(model.get("last_prediction"))
    training = _dict(prediction.get("training"))
    validation = _dict(prediction.get("validation"))
    signal = _dict(opportunity.get("signal"))
    counts = _dict(model.get("counts"))
    feed = _dict(data.get("feed"))
    comparison = _dict(data.get("comparison"))
    accounts = [a for a in (data.get("accounts") or []) if isinstance(a, dict)]
    state = data.get("state", "waiting_data")
    ready = prediction.get("ready") is True
    reason = (prediction.get("reason") or model.get("reason")
              or _dict(data.get("last_signal")).get("reason")
              or "等待首个有效信号，建立可追溯的概率样本。")
    observations = model.get("observations", counts.get("observations"))
    settled = model.get("settled", counts.get("settled"))
    unknown = sum(int(_dict(a.get("execution")).get("unknown_order_count") or 0) for a in accounts)
    intro = f'''<section class="overview">
      <div><p class="eyebrow">独立研究 · 持有至官方结算</p><h2>{_text(STATE_NAMES.get(state, state))}</h2>
      <p class="muted">更新时间 {_text(_time(data.get("as_of")))} · 北京时间<br>实验开始 {_text(_time(data.get("start_at")))}</p></div>
      <div class="status-note"><span class="signal-light {'green' if ready else 'amber'}"></span><div><b>{'概率已通过当前研究门槛' if ready else '先验证概率，再分配仓位'}</b><p>{_text(reason)}</p></div></div>
    </section>
    <section class="top-metrics" aria-label="研究概况">
      {_metric('独立候选市场', _fmt(observations, 0), '每个市场只记录首次候选')}
      {_metric('已取得官方结果', _fmt(settled, 0), '未结算结果不进入学习')}
      {_metric('资金管理对照', _fmt(len(accounts), 0), '各自独立的模拟钱包')}
      {_metric('未知订单', _fmt(unknown, 0), '按实际执行记录保留')}
    </section>'''
    probability = f'''<section class="panel probability"><div class="section-title"><div><p class="eyebrow">PROBABILITY & COST</p><h2>本次概率与成本</h2></div><span class="pill {'good' if ready else 'warm'}">{'可用于本次评估' if ready else '观察 · 尚未通过'}</span></div>
      <div class="probability-grid">
        {_metric('原始模型分数', _percent(prediction.get('raw_score', signal.get('confidence'))), '不是经过校准的胜率')}
        {_metric('经验概率 p', _percent(prediction.get('p_est')), '仅使用此前已知的官方结果')}
        {_metric('保守概率 p', _percent(prediction.get('p_conservative')), '考虑样本与时间块不确定性')}
        {_metric('参考含费成本 c', _money(opportunity.get('quote_cost')), '每份实际支出；各金额重新扫档')}
      </div><div class="formula"><span>分数凯利</span><code>f = min(仓位上限, λ × max(0, (p − c) / (1 − c)))</code></div>
      <p class="muted">候选方向：<b>{_text(opportunity.get('side') or signal.get('side') or prediction.get('side') or '—')}</b> · 距离结算：{_fmt(prediction.get('time_left'), 0)} 秒 · 分组：{_text(prediction.get('bucket') or '—')}</p>
      <div class="validation-grid"><div><h3>当前分组训练证据</h3><p>独立市场 <b>{_fmt(training.get('markets'), 0)} / {_fmt(policy.get('min_training_markets'), 0)}</b> · 时间块 <b>{_fmt(training.get('blocks'), 0)} / {_fmt(policy.get('min_training_blocks'), 0)}</b><br>覆盖 <b>{_fmt(training.get('span_seconds') / 3600 if _number(training.get('span_seconds')) else None, 1)} 小时</b> / {_fmt(policy.get('min_training_span_seconds') / 3600 if _number(policy.get('min_training_span_seconds')) else None, 0)} 小时</p></div>
      <div><h3>已落地的前向概率验证</h3><p>市场 <b>{_fmt(validation.get('markets'), 0)} / {_fmt(policy.get('min_validation_markets'), 0)}</b> · 时间块 <b>{_fmt(validation.get('blocks'), 0)} / {_fmt(policy.get('min_validation_blocks'), 0)}</b> · 校准偏差 <b>{_percent(validation.get('calibration_gap'))}</b></p>
      <p>经验概率 Brier <b>{_fmt(validation.get('brier_est'), 4)}</b> / 原始分数 <b>{_fmt(validation.get('brier_raw'), 4)}</b><span class="muted">（越小越好）</span></p></div></div>
      <p class="caption">门槛属于冻结的研究规则，通过不代表未来盈利。没有可靠概率时目标仓位为 0，继续记录机会和官方结果。</p>
    </section>'''
    cards = []
    rows = []
    for account in accounts:
        execution = _dict(account.get("execution"))
        sizing = _dict(account.get("sizing")) or _dict(execution.get("kelly")) or _dict(execution.get("sizing"))
        attempt = _dict(sizing.get("last_attempt"))
        attempt_detail = _dict(attempt.get("detail"))
        sizing = _dict(attempt_detail.get("sizing")) or sizing
        event = _dict(execution.get("last_event"))
        risk = _dict(account.get("risk"))
        fraction = sizing.get("fraction")
        label = account.get("label", account.get("key", "—"))
        phase_text = " · ".join(f'{_text(k)} {_text(v)}' for k, v in _dict(execution.get("counts")).items()) or "尚无模拟订单"
        sizing_reason = sizing.get("reason") or attempt_detail.get("reason") or event.get("message") or "等待共同机会与概率验证"
        ceiling = sizing.get("effective_cost_ceiling")
        ceiling_row = (f'<div><dt>到达成交含费成本上限 / 份</dt><dd>${_fmt(ceiling, 4)}</dd></div>'
                       if _number(ceiling) else "")
        sizing_cost = sizing.get("sizing_effective_cost")
        quote_cost = sizing.get("effective_cost")
        cards.append(f'''<article class="account-card"><div class="account-head"><span class="mini-label">独立模拟账户</span><h3>{_text(label)}</h3></div>
          <div class="balance"><span>已实现净盈亏</span><strong>{_signed_money(account.get('realized_pnl'))}</strong></div>
          <dl><div><dt>前向模拟成交</dt><dd>{_fmt(account.get('trade_count'), 0)} 笔</dd></div>
          <div><dt>初始资金</dt><dd>{_money(account.get('initial_balance'))}</dd></div><div><dt>可用现金</dt><dd>{_money(account.get('cash_balance'))}</dd></div>
          <div><dt>未结算成本</dt><dd>{_money(account.get('open_cost'))}</dd></div><div><dt>本次计划预算</dt><dd>{_money(sizing.get('amount', sizing.get('target_budget')))}</dd></div>
          <div><dt>本次使用仓位比例</dt><dd>{_percent(sizing.get('used_fraction'))}</dd></div>
          <div><dt>保守定仓成本 / 份</dt><dd>{'$' + _fmt(sizing_cost, 4) if _number(sizing_cost) else '—'}</dd></div>
          <div><dt>当前全量报价含费成本 / 份</dt><dd>{'$' + _fmt(quote_cost, 4) if _number(quote_cost) else '—'}</dd></div>{ceiling_row}</dl>
          <p class="account-reason">{_text(sizing_reason)}</p><p class="caption">{phase_text}</p></article>''')
        rows.append('<tr>' + ''.join((
            f'<th scope="row">{_text(label)}</th>',
            f'<td>{_fmt(account.get("settled_rounds"), 0)}</td>',
            f'<td>{_percent(account.get("win_rate"), fraction=False)}</td>',
            f'<td>{_signed_money(account.get("realized_pnl"))}</td>',
            f'<td>{_money(account.get("max_drawdown"))}</td>',
            f'<td>{_signed_money(account.get("worst_day_pnl"))}</td>',
            f'<td>{_fmt(account.get("trade_count"), 0)}</td>',
        )) + '</tr>')
    accounts_html = '<section class="account-grid" aria-label="三个独立资金管理对照">' + ''.join(cards) + '</section>'
    table = f'''<section class="panel"><div class="section-title"><div><p class="eyebrow">ACTUAL LEDGERS</p><h2>三个账户实际结果</h2></div><span class="pill">Paper</span></div>
      <div class="table-scroll" tabindex="0" role="region" aria-label="策略对照表，可横向滚动"><table><thead><tr><th>账户</th><th>已结算</th><th>胜率</th><th>已实现净盈亏</th><th>最大已实现回撤</th><th>最差一天净盈亏</th><th>实际成交</th></tr></thead><tbody>{''.join(rows) or '<tr><td colspan="7">正在读取独立账户</td></tr>'}</tbody></table></div>
      <p class="caption">{_text(comparison.get('note') or '三个账户共享候选信号，分别按目标金额计算深度、费用和实际模拟成交。资金和结果不能相加；成交机会或最小订单限制可能不同。')}</p>
      <p class="caption">上表是各自实际账本，不是对缺失成交的补算。已实现回撤不包含未结算持仓的价格波动。</p></section>'''
    common_rows = []
    for row in comparison.get("rows") or []:
        if not isinstance(row, dict):
            continue
        common_rows.append('<tr>' + ''.join((
            f'<th scope="row">{_text(row.get("label", row.get("key", "—")))}</th>',
            f'<td>{_fmt(row.get("settled_trades"), 0)}</td>',
            f'<td>{_fmt(row.get("no_entry"), 0)}</td>',
            f'<td>{_percent(row.get("win_rate"), fraction=False)}</td>',
            f'<td>{_signed_money(row.get("pnl"))}</td>',
            f'<td>{_money(row.get("drawdown"))}</td>',
            f'<td>{_signed_money(row.get("worst_day_pnl"))}</td>',
        )) + '</tr>')
    common = f'''<section class="panel"><div class="section-title"><div><p class="eyebrow">MATCHED OPPORTUNITIES</p><h2>相同机会对照</h2></div><span class="pill">三账户完整证据交集</span></div>
      <div class="probability-grid comparison-counts">
      {_metric('全部采样机会', _fmt(comparison.get('opportunities'), 0))}
      {_metric('概率已过门机会', _fmt(comparison.get('qualified_opportunities'), 0))}
      {_metric('完整可比较机会', _fmt(comparison.get('complete_opportunities'), 0))}
      {_metric('待结算 / 缺少证据', _fmt(comparison.get('incomplete_opportunities'), 0))}
      </div><div class="table-scroll" tabindex="0" role="region" aria-label="相同机会对照表，可横向滚动"><table><thead><tr><th>账户</th><th>已结成交</th><th>确认未入场</th><th>成交胜率</th><th>净盈亏</th><th>已实现回撤</th><th>最差一天</th></tr></thead><tbody>{''.join(common_rows) or '<tr><td colspan="7">尚无完整可比较机会</td></tr>'}</tbody></table></div>
      <p class="caption">{_text(comparison.get('note') or '仅纳入三账户执行及结算证据均完整的共同机会；未结算或未知订单不补算成零收益。')}</p>
      <p class="caption">每个账户仍按自身金额扫档，成交量、费用及最低订单限制可能不同。对照不代表实盘成交效果，收益不能相加。</p></section>'''
    errors = _dict(data.get("errors"))
    issues = ''.join(f'<li><b>{_text(k)}</b> · {_text(v)}</li>' for k, v in errors.items())
    details = {"feed": feed, "errors": errors, "config_id": data.get("config_id"),
               "probability": prediction,
               "accounts": [{"key": a.get("key"), "risk": a.get("risk"),
                             "execution": a.get("execution")} for a in accounts]}
    diagnostics = f'''<section class="panel compact"><div class="section-title"><h2>运行与执行状态</h2><span class="pill {'good' if feed.get('ready') else 'warm'}">{'行情就绪' if feed.get('ready') else '行情状态待核对'}</span></div>
      {('<ul class="issues">'+issues+'</ul>') if issues else '<p class="muted">当前未报告程序错误；采样、概率等待与实际执行状态见诊断。</p>'}
      <details><summary>展开只读诊断</summary><pre>{_text(json.dumps(details, ensure_ascii=False, indent=2, allow_nan=False))}</pre></details>
    </section>'''
    watch = _dict(data.get("entry_watch"))
    entry = ""
    if watch:
        latest = _dict(watch.get("latest"))
        states = {"WAITING": "等卖价回落", "TRIGGERED": "正在分配到模拟账户",
                  "EVALUATED": "已交给模拟账户判断", "REVERSED": "BTC 反向，已取消", "EXPIRED": "已到期"}
        last = (f'<p class="caption">最近一场 {_text(latest.get("round_id"))} · {_text(latest.get("side"))}'
                f' · 最高卖价 {_fmt(latest["limit"]*100 if _number(latest.get("limit")) else None, 1)}¢'
                f' · {_text(states.get(latest.get("status"), "—"))}</p>') if latest else ""
        entry = f'''<section class="panel"><div class="section-title"><h2>等价开仓 · 前向模拟</h2></div>
          <p>首报过贵时最多等 60 秒。首次出现含费优势至少 2 个百分点的可买盘口时，BTC 现价和 TWAP 都须在开盘基准的原方向。此时现价已经转向或回到基准，就取消本场跟进。</p>
          <div class="probability-grid">{_metric("累计等价场次", _fmt(watch.get("watched"), 0))}
          {_metric("正在等价", _fmt(watch.get("waiting"), 0))}{_metric("达到买价场次", _fmt(watch.get("triggered"), 0))}
          {_metric("到期 / 反向取消", _fmt(watch.get("expired"), 0) + " / " + _fmt(watch.get("reversed"), 0))}</div>{last}</section>'''
    shadow = _pullback_shadow_panel(_dict(data.get("pullback_shadow")))
    return intro + entry + shadow + accounts_html + probability + common + table + diagnostics


STYLE = """
:root{color-scheme:dark;--bg:#0b1017;--panel:#121a25;--line:#263243;--muted:#92a2b8;--ink:#e6edf6;--green:#55d6a0;--red:#ff8992;--gold:#e6c377;--blue:#83b4fc}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.65 -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif}main{max-width:1360px;margin:auto;padding:32px 28px 48px}a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}header{display:flex;align-items:center;justify-content:space-between;gap:20px;padding-bottom:22px;border-bottom:1px solid var(--line)}h1,h2,h3,p{margin:0}h1{font-size:23px;letter-spacing:.02em}h2{font-size:19px;line-height:1.4}h3{font-size:15px}header p{color:var(--muted);margin-top:6px}.header-side{text-align:right;white-space:nowrap}.pill{display:inline-block;border:1px solid var(--line);border-radius:30px;padding:4px 11px;font-size:11px;letter-spacing:.05em;color:var(--muted);white-space:nowrap}.pill.good{color:var(--green);border-color:#28513f;background:#10251e}.pill.warm{color:var(--gold);border-color:#51452b;background:#241f15}.eyebrow,.mini-label{font-size:10px;letter-spacing:.13em;text-transform:uppercase;color:var(--muted)}.eyebrow{margin-bottom:7px}.muted,.caption{color:var(--muted)}.caption{font-size:12px;margin-top:13px}.overview{display:grid;grid-template-columns:1fr 1.1fr;align-items:center;gap:28px;padding:28px 0 24px}.overview h2{font-size:25px}.overview .muted{font-size:12px;margin-top:8px}.status-note{display:flex;gap:12px;align-items:flex-start;padding:18px 20px;background:#101923;border:1px solid var(--line);border-radius:12px}.status-note p{font-size:12px;color:var(--muted);margin-top:5px}.signal-light{flex:0 0 8px;width:8px;height:8px;border-radius:50%;margin-top:7px}.signal-light.amber{background:var(--gold);box-shadow:0 0 12px #e6c37738}.signal-light.green{background:var(--green);box-shadow:0 0 12px #55d6a038}.top-metrics{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:20px}.top-metrics .metric{border:1px solid var(--line);border-radius:10px;padding:16px;background:#0e1620}.metric{min-width:0}.metric>span{display:block;color:var(--muted);font-size:12px}.metric strong{display:block;font-size:24px;font-weight:600;font-variant-numeric:tabular-nums;line-height:1.5}.metric small{display:block;color:var(--muted);font-size:11px;margin-top:2px}.account-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px;margin-bottom:20px}.account-card{padding:20px;border:1px solid var(--line);border-top:2px solid #526c92;border-radius:12px;background:var(--panel);min-width:0}.account-card:nth-child(2){border-top-color:#61b6ae}.account-card:nth-child(3){border-top-color:var(--gold)}.account-head h3{font-size:18px;margin:4px 0 15px}.balance{border-bottom:1px solid var(--line);padding-bottom:16px;margin-bottom:14px}.balance>span{color:var(--muted);font-size:12px}.balance strong{display:block;font-size:31px;line-height:1.5;font-weight:600;font-variant-numeric:tabular-nums}.positive{color:var(--green)}.negative{color:var(--red)}dl{margin:0;display:grid;gap:7px}dl>div{display:flex;gap:8px;justify-content:space-between}dt{color:var(--muted);font-size:12px}dd{margin:0;font-variant-numeric:tabular-nums}dd,dt{min-width:0;overflow-wrap:anywhere}.account-reason{padding-top:13px;margin-top:14px;border-top:1px solid var(--line);font-size:12px;overflow-wrap:anywhere}.panel{padding:22px;border:1px solid var(--line);border-radius:12px;background:var(--panel);margin-bottom:20px;min-width:0}.section-title{display:flex;align-items:center;justify-content:space-between;gap:14px;margin-bottom:20px}.probability-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:18px}.probability-grid .metric strong{font-size:27px}.formula{display:flex;gap:18px;align-items:center;background:#0d141e;padding:13px 16px;border-radius:8px;margin:20px 0 13px}.formula>span{font-size:12px;white-space:nowrap;color:var(--gold)}code{font:13px/1.7 ui-monospace,SFMono-Regular,Consolas,monospace;overflow-wrap:anywhere}.validation-grid{display:grid;grid-template-columns:1fr 1fr;gap:24px;border-top:1px solid var(--line);padding-top:18px;margin-top:18px}.validation-grid h3{font-size:13px;margin-bottom:7px}.validation-grid p{font-size:12px;color:var(--muted)}.validation-grid b{font-weight:500;color:var(--ink)}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums;white-space:nowrap}th,td{padding:13px 12px;text-align:right;border-bottom:1px solid var(--line)}thead th{font-size:11px;color:var(--muted);font-weight:500}th:first-child{text-align:left}tbody th{font-size:13px;font-weight:500}tbody tr:last-child th,tbody tr:last-child td{border-bottom:0}.table-scroll{overflow:auto;overscroll-behavior-inline:contain;margin-top:10px;border-radius:5px}.table-scroll:focus-visible,summary:focus-visible,a:focus-visible{outline:2px solid var(--blue);outline-offset:3px}.compact .section-title{margin-bottom:8px}.issues{color:var(--red);padding-left:20px;overflow-wrap:anywhere}summary{color:var(--blue);cursor:pointer;padding:12px 0;font-size:12px}pre{font:11px/1.7 ui-monospace,monospace;background:#0b111a;padding:15px;border-radius:7px;white-space:pre-wrap;overflow-wrap:anywhere;color:var(--muted);max-height:480px;overflow:auto}footer{font-size:12px;color:var(--muted);display:flex;justify-content:space-between;gap:18px}.refresh-status{font-size:11px;color:var(--muted);min-height:18px;margin-top:8px}.refresh-status.stale{color:var(--gold)}#dashboard{transition:opacity .16s ease}.refreshing #dashboard{opacity:.94}.refresh-line{height:2px;width:100%;background:transparent;overflow:hidden}.refreshing .refresh-line:after{content:'';display:block;width:25%;height:100%;background:linear-gradient(90deg,transparent,var(--blue),transparent);animation:scan 1s linear infinite}@keyframes scan{from{transform:translateX(-100%)}to{transform:translateX(500%)}}.skeleton{background:linear-gradient(90deg,#152030,#223147,#152030);background-size:200% 100%;animation:skeleton 1.6s ease infinite;height:16px;width:8em;border-radius:4px}@keyframes skeleton{to{background-position:-200% 0}}
@media(max-width:900px){main{padding:24px 20px}.overview{grid-template-columns:1fr 1fr;gap:18px}.account-grid{gap:10px}.account-card{padding:15px}.balance strong{font-size:27px}.probability-grid{grid-template-columns:repeat(2,minmax(0,1fr));row-gap:20px}}
@media(max-width:640px){main{padding:20px 14px 32px}header{align-items:flex-start;gap:10px}h1{font-size:18px}header p{font-size:11px}.header-side .pill{font-size:9px;padding:3px 7px}.header-side{white-space:normal;max-width:110px}.overview{grid-template-columns:1fr;gap:15px;padding:22px 0 18px}.overview h2{font-size:22px}.top-metrics{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.account-grid{grid-template-columns:1fr}.panel{padding:17px}.section-title{align-items:flex-start}.section-title h2{font-size:17px}.account-card{padding:18px}.account-head h3{font-size:17px}.balance strong{font-size:30px}.probability-grid{gap:14px}.probability-grid .metric strong{font-size:24px}.validation-grid{grid-template-columns:1fr;gap:16px}.formula{display:block;padding:12px}.formula>span{display:block;margin-bottom:5px}.formula code{font-size:12px}.section-title .pill{font-size:10px}footer{flex-direction:column;gap:6px}}
@media(prefers-reduced-motion:reduce){*,*:before,*:after{animation:none!important;transition:none!important}}
"""

SCRIPT = """(() => {
  let busy = false;
  const marker = document.getElementById('refresh-status');
  async function refresh() {
    if (busy || document.hidden) return;
    busy = true;
    const abort = new AbortController();
    const timeout = setTimeout(() => abort.abort(), 8000);
    document.body.classList.add('refreshing');
    try {
      const response = await fetch('/fragment', {cache:'no-store', signal:abort.signal});
      if (!response.ok) throw new Error('status');
      const html = await response.text();
      const current = document.getElementById('dashboard');
      const open = current.querySelector('details')?.open;
      const scrolls = [...current.querySelectorAll('.table-scroll')].map(x => x.scrollLeft);
      current.innerHTML = html;
      if (open && current.querySelector('details')) current.querySelector('details').open = true;
      current.querySelectorAll('.table-scroll').forEach((x, i) => {x.scrollLeft = scrolls[i] || 0;});
      marker.textContent = '每 5 秒更新 · 只读连接';
      marker.classList.remove('stale');
    } catch (_) {
      marker.textContent = '更新暂不可用 · 保留上次快照，数据可能已过期';
      marker.classList.add('stale');
    } finally {
      clearTimeout(timeout);
      document.body.classList.remove('refreshing');
      busy = false;
    }
  }
  setInterval(refresh, 5000);
  document.addEventListener('visibilitychange', () => {if (!document.hidden) refresh();});
})();"""


def page(data):
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>KELLY-R1 · 凯利稳健版</title><style>' + STYLE + '</style></head><body><main>'
            '<header><div><h1>KELLY-R1 <span class="muted">/</span> 凯利稳健版</h1>'
            '<p>同一机会，三种仓位方法。概率与成本先于仓位。</p></div>'
            '<div class="header-side"><span class="pill good">PAPER ONLY · 独立运行</span>'
            '<p id="refresh-status" class="refresh-status" role="status">每 5 秒更新 · 只读连接</p></div></header>'
            '<div class="refresh-line" aria-hidden="true"></div><div id="dashboard">' + fragment(data) + '</div>'
            '<footer><span>三个独立虚拟钱包，各自初始 $1,000；资金与收益不能相加。未连接实盘下单。</span>'
            '<span><a href="/api/status">JSON 状态</a> · <a href="/health">进程健康</a></span></footer>'
            '</main><script>' + SCRIPT + '</script></body></html>')


def _loopback(value):
    if value == "localhost":
        return True
    try:
        return ip_address(value).is_loopback
    except ValueError:
        return False


def serve(server_address, snapshot):
    """Create a loopback HTTP server with no mutations or credential access."""
    bind, port = server_address
    if not _loopback(bind):
        raise ValueError("Kelly status must bind to loopback")

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status, kind, body, head=False):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; connect-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            if not head:
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def _valid_request(self):
            try:
                host = self.headers.get("Host", "")
                parsed = urlsplit("//" + host)
                _ = parsed.port
                valid = (parsed.username is None and parsed.password is None
                         and not parsed.path and not parsed.query and not parsed.fragment
                         and _loopback(parsed.hostname or "") and _loopback(self.client_address[0]))
                origin = self.headers.get("Origin")
                if origin:
                    origin_url = urlsplit(origin)
                    valid = valid and origin_url.scheme == "http" and origin_url.netloc == host
                return valid
            except (ValueError, TypeError):
                return False

        def _read(self, head=False):
            if not self._valid_request():
                self._reply(403, "text/plain", b"Loopback same-origin only", head)
                return
            path = urlsplit(self.path).path
            if path not in ("/", "/fragment", "/api/status", "/health"):
                self._reply(404, "text/plain", b"Not found", head)
                return
            try:
                data = snapshot()
                # Validate the entire source even for HTML and health; never serve
                # NaN as a plausible account metric or advertise invalid state.
                encoded = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
                if path == "/health":
                    health = {"ok": data.get("state") != "stopped", "mode": data.get("mode"),
                              "strategy_id": data.get("strategy_id"), "state": data.get("state"),
                              "feed_ready": bool(_dict(data.get("feed")).get("ready"))}
                    encoded = json.dumps(health, ensure_ascii=False, allow_nan=False).encode()
                elif path in ("/", "/fragment"):
                    encoded = (page(data) if path == "/" else fragment(data)).encode()
            except Exception:
                self._reply(503, "text/plain; charset=utf-8", "凯利研究状态暂不可读".encode(), head)
                return
            self._reply(200, "text/html; charset=utf-8" if path in ("/", "/fragment")
                        else "application/json; charset=utf-8", encoded, head)

        def do_GET(self):
            self._read()

        def do_HEAD(self):
            self._read(True)

        def _denied(self):
            self._reply(405, "text/plain", b"Read-only endpoint")

        do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _denied

        def log_message(self, *_):
            return

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in bind else socket.AF_INET
        daemon_threads = True

    return Server((bind, port), Handler)
