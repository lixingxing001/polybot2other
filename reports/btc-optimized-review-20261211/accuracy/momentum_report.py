"""生成事后共性、原账户与逐帧成交对照。"""
import json
from pathlib import Path

HERE=Path(__file__).resolve().parent
def read(name):
    return json.loads((HERE/name).read_text())
def pct(w,n):
    return f'{w}/{n}（{w/n:.1%}）' if n else '无信号'
def pnl(p):
    return f'{p:+.2f}'

text=['# 短期方向与慢均价的复验',
      '',
      'BTC 主账户（优化版）的模型在距离收盘至少一分钟时，以当时现价预测最终一分钟均价，过去两分钟的变动幅度用于估计不确定性。方向持续性另行检验。最初选的规则要求现价近 30 秒涨跌和最近发布的 60 秒 TWAP 都支持买入方向。三个原归档、两种延迟共六组逐帧回放里，六组候选的扣费结果均为负。',
      '',
      '查看原模拟成交后发现了另一种情况：近 30 秒现价涨跌已经支持拟买方向，但慢均价尚处于本局开盘基准另一侧。该候选是在查看输赢后发现的，历史表现可能高估未来表现。它沿用原策略所有入场条件和执行规则。两行信息都要求决策时已收到，价格相等不满足条件。慢均价落后并不能证明现价刚刚越过基准。',
      '',
      '## 当前服务器模拟账本',
      '',
      '| 下单前观察 | 笔数 | 方向命中 | 扣费净盈亏（美元） |',
      '|---|---:|---:|---:|']

groups=read('momentum_ledger.json')['0']['groups']['全期']
for k,title in [('motion=1/twap=1','30 秒动量与 60 秒均价都支持'),('motion=0/twap=1','30 秒动量未支持，均价已支持'),
                ('motion=1/twap=0','动量已支持，均价仍在另一侧'),('missing','缺少完整新鲜记录')]:
    v=groups[k]
    text.append(f"| {title} | {v['n']} | {pct(v['wins'],v['n'])} | {pnl(v['net'])} |")
text.extend(['','候选的 99 笔成交来自 98 个市场，按各市场首笔成交方向是 71 胜。该组平均信号卖一 63.33 美分，开仓时间中位数为开局 85 秒；两个指标都支持的组为 65.82 美分、开局 48 秒。不同买价与入场时机也影响输赢，不能把差异全部归因于慢均价。',
    '',
    '## 独立资金路径回放',
    '',
    '统一本金 $1,000，每笔 $20，取到达时盘口深度的 50%。每格命中率为分子/分母。每局首笔信号记录第一个通过策略判断的方向，可能没有成交。首笔成交按每个市场实际成交的第一笔统计。',
    '',
    '| UTC 日期 | 到达延迟 | 策略 | 每局首个信号命中 | 每局首笔成交命中 | 全部成交命中 | 净盈亏（美元） | 最大已实现回撤（美元） |',
    '|---|---:|---|---:|---:|---:|---:|---:|'])
for p,title in [('oct','10/29 至 10/31'),('nov','11/25 至 11/29'),('dec','12/08 至 12/10'),('extra','11/30 至 12/01 中午')]:
    for d in (1,3):
        for mode,label in [('original','原版'),('crossing','候选')]:
            z=read(f'momentum-{p}-{d}s-{mode}.json')
            text.append(f"| {title} | {d} 秒 | {label} | {pct(z['first_signal_wins'],z['first_signal_markets'])} | {pct(z['first_market_wins'],z['unique_markets'])} | {pct(z['wins'],z['trades'])} | {pnl(z['net'])} | {z['realized_drawdown']:.2f} |")
text.extend(['','新增的 11/30 和 12/01 按既定规则复验。公开日历有 576 个市场，归档覆盖其中 433 个，含 11/30 完整一天与 12/01 至 UTC 12:00 开场。所有有观测的市场均有与官方合约交叉匹配的结算回执。两种模拟延迟共享相同市场和结果，不可合并计样本。',
    '',
    '横跨上述四段，按市场首笔实际成交，每个 UTC 日同步重采样两组并重复一万次。下表的区间仅描述日间波动。13 个有成交的日期含不完整的交易日，且规则由历史账本提出，区间未校正候选筛选偏差。',
    '',
    '| 延迟 | 原版 | 候选 | 首笔准确率差 | 日分块重采样 95% 区间（百分点） |',
    '|---|---:|---:|---:|---:|'])
math=read('momentum_summary.json')
for d in (1,3):
    z=math[str(d)]['oct+nov+dec+extra']
    a,b=z['mode']['original'],z['mode']['crossing']
    lo,hi=z['paired_day_resample_difference_pp']
    text.append(f"| {d} 秒 | {pct(a['won'],a['n'])} | {pct(b['won'],b['n'])} | {100*(b['won']/b['n']-a['won']/a['n']):+.2f} 个百分点 | {lo:+.2f} 至 {hi:+.2f} |")
text.extend(['','[原委托事前信号与逐笔结算](momentum-ledger-audit.json.gz) · [市场对照与逐日统计](momentum_summary.json) · [逐场回放实现](momentum.py)'])
(HERE/'momentum-方向确认复验.md').write_text('\n'.join(text)+'\n')
