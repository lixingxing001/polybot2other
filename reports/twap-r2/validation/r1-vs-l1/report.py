"""Render the directly comparable results after the corresponding windows have replayed."""
import json
from pathlib import Path

HERE=Path(__file__).resolve().parent
WINDOWS={'november':'11/27–28 北京','2026-10-29':'10/29 UTC','2026-10-30':'10/30 UTC',
         '2026-10-31':'10/31 UTC','october-full':'10/29–31 UTC 连续账户'}
NAMES={'R1':'原版 R1','L1_base':'L1 基础','L1_stress':'L1 压力'}


def dollars(x,signed=False):
    return ('−' if x<0 else '+' if signed and x>0 else '')+'$'+f'{abs(x):,.2f}'


def pct(x):
    return f'{x*100:.2f}%' if x is not None else '—'


def comparison_line(name, window):
    original = window['results']['R1']
    lead = window['results']['L1_base']
    difference = lead['realized'] - original['realized']
    return (f"{name}共 {window['opening_markets']} 场。原版 R1 买入 {original['entries']} 场，"
            f"扣费净盈亏 {dollars(original['realized'], True)}。L1 基础买入 {lead['entries']} 场，"
            f"扣费净盈亏 {dollars(lead['realized'], True)}。L1 相对原版的净收益差额为 {dollars(difference, True)}。")


def render():
    results={k:json.loads((HERE/(k+'.json')).read_text()) for k in WINDOWS if (HERE/(k+'.json')).exists()}
    lines=['# 全场原版 R1 与候选 L1 的同窗回放','',
           '原版 R1 使用原始 TWAP 的全场信号、3 个百分点买入优势和 2 个百分点卖出优势。L1 使用已冻结的币安领先信号及末段入场条件。每条策略和每种情景各有 $1,000，每个市场含费最多 $10。L1 研究里使用相同末段筛选与 6 个百分点门槛的对照不进入本表。','',
           '| 窗口 | 策略 | 成交 / 全部市场 | 全市场成交率 | 成交 / 出现买入意图的市场 | 有意图市场成交率 | 卖出 / 结算笔数 | 扣费净盈亏 | 已实现最大回撤 | 手续费 |',
           '|---|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    for window,r in results.items():
        for name,v in r['results'].items():
            cnt=v.get('observed_buy_pending_markets',v['markets_with_intents'])
            lines.append(f"| {WINDOWS[window]} | {NAMES[name]} | {v['entries']} / {r['opening_markets']} | {pct(v['entry_rate_all_markets'])} | {v['entries']} / {cnt} | {pct(v['fill_rate_among_intent_markets'])} | {v['early_exits']} / {v['settled']} | {dollars(v['realized'],True)} | {dollars(v['max_realized_drawdown'])} | {dollars(v['fees'])} |")
    for key in ('november', 'october-full'):
        if key in results:
            lines.extend(['', comparison_line(WINDOWS[key], results[key])])
    independent_run = HERE.parents[1] / 'lead' / 'octfull' / 'results.json'
    if 'october-full' in results and independent_run.exists():
        fields = ('entries', 'early_exits', 'settled', 'fees', 'realized', 'max_realized_drawdown',
                  'cash', 'open_cost', 'markets_with_intents')
        reference = json.loads(independent_run.read_text())['results']
        scenarios = [row for row in reference if not row['control']]
        assert {row['scenario'] for row in scenarios} == {'base', 'stress'}
        for row in scenarios:
            ours = results['october-full']['results']['L1_' + row['scenario']]
            assert all(abs(ours[field] - row[field]) < 1e-8 for field in fields)
        lines.extend(['', '10 月三日全窗的 L1 基础和压力情景均与另一份冻结脚本复算一致。逐项核对了买入、提前卖出和结算笔数、费用、净盈亏、最大已实现回撤、现金、未平仓成本及意图市场数。[独立回放结果](../../lead/octfull/results.json)'])
    lines.extend(['','11 月 27–28 日是按时间留出的样本，原版在这两天的合计表现此前已经公开。10 月三个完整 UTC 日是预先登记的扩展窗口，其中每天 12:00–13:00 共 36 场已在先前的短窗口验证中使用。该短窗口包含在下表的三日结果内。','',
                  '## 盘口与结算覆盖','',
                  '| 窗口 | 总市场 | 有可核对双边盘口 | 原版可估概率 | 末 120 秒有盘口 | 末 120 秒可估概率 | 有官方结果到达 | 费率系数 |',
                  '|---|---:|---:|---:|---:|---:|---:|---|'])
    for w,r in results.items():
        rate='、'.join(f'{k}（{v} 场）' for k,v in r['fees_by_market'].items())
        lines.append(f"| {WINDOWS[w]} | {r['opening_markets']} | {r['quoted_full_round']} | {r['model_full_round']} | {r['quoted_last_120s']} | {r['model_last_120s']} | {r['official_result_receipts']} | {rate} |")
    lines.extend(['','全市场成交率的分母包含缺少合格行情的市场。另列的成交率分母为逐场去重后真正出现过买入待确认意图的市场，重复发单只计一场。卖出和结算分别计笔，部分卖出后还有余仓的市场可能同时出现在两列。最大回撤只计实际卖出和官方结算的净收益。逐日各自以 $1,000 起步，三日连续账户使用一份初始现金并沿真实到账顺序处理各笔结果。','',
        '10 月逐场核对官方代币、condition、费用启用、taker 费率和指数。盘口由已先接收到的消息重建，两方向均须合格，最多使用归档可见的第一档数量。开盘基准须与 Chainlink 官方开盘 TWAP 对上。正式结算消息到达后才入账。11 月沿用原始冻结账本 0.05 费率系数和五秒最佳档采样，收盘前最后十秒缺失。币安历史没有本机接收时间，L1 基础假设完整一秒 K 线结束后 0.5 秒可知，压力假设 1.5 秒；订单分别至少等待 1 秒和 6 秒，压力最多分到显示份额的 25%。','','## 复现','',
        '```sh','for window in november 2026-10-29 2026-10-30 2026-10-31 october-full; do',
        '  PYTHONPATH=src:scripts python3.11 reports/twap-r2/validation/r1-vs-l1/compare.py "$window"',
        'done','python3.11 reports/twap-r2/validation/r1-vs-l1/report.py','```',''])
    (HERE/'README.md').write_text('\n'.join(lines))


if __name__=='__main__':render()
