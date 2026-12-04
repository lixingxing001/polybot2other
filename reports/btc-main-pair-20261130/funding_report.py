"""Summarize the two BTC accounts at $1,000 capital and a fixed $20 order budget."""
from collections import Counter
import csv
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path

from report import bj, money, stats


HERE = Path(__file__).resolve().parent
OUT = HERE / 'capital-1000'
PERIODS = {'oct': '10/29–10/31', 'nov': '11/25–11/29'}
ACCOUNTS = {'main20': '主账户', 'opt20': '主账户（优化版）'}


def summarize():
    verification = json.loads((OUT / 'framework-check.json').read_text())
    previous = json.loads((HERE / 'results.json').read_text())
    metrics = {}
    baseline_trades = []
    for period in PERIODS:
        scenarios = [('main20', 300, 1), ('opt20', 100, 1), ('main20', 300, 3),
                     ('opt20', 100, 3), ('main20-loss100', 100, 1)]
        for scenario, risk_limit, delay in scenarios:
            key = f'{period}-{scenario}-{delay}s'
            with gzip.open(OUT / (key + '.json.gz'), 'rt') as f:
                run = json.load(f)
            assert run['initial_balance'] == 1000
            assert run['rule'] == dict(stake_dollars=20, max_open_trades=2, max_daily_loss=risk_limit)
            assert run['strategy'] == ('MAIN_OPTIMIZED' if scenario == 'opt20' else 'MAIN')
            assert all(run[k] == v for k, v in previous['periods'][period].items())
            trades = run['trades']
            assert len({(t['round_id'], t['side']) for t in trades}) == len(trades)
            assert all(t['requested_cash'] == 20 and 0 < t['stake'] <= 20.000001 and t['status'] == 'SETTLED' for t in trades)
            s = stats(trades, initial_balance=run['initial_balance'])
            assert abs(s['cash'] - run['cash']) < .00001
            assert abs(s['net'] - run['realized']) < .00001
            assert s['n'] == run['orders'].get('FILLED', 0) + run['orders'].get('PARTIAL', 0)
            assert s['n'] == verification[key]['fills'] and abs(s['net'] - verification[key]['net']) < .01
            s.update(orders=run['orders'], max_trade_cost=max(t['stake'] for t in trades),
                     daily_loss_limit=risk_limit)
            # Attribute each fill to the UTC opening date, even if the official receipt arrives later.
            s['daily_trade_count'] = Counter(datetime.fromtimestamp(t['opened_at'], timezone.utc).date().isoformat()
                                             for t in trades)
            metrics[key] = s
            if scenario in ACCOUNTS and delay == 1:
                for t in trades:
                    baseline_trades.append(dict(window=period, strategy=run['strategy'], initial_USD=1000,
                                                submitted_beijing=bj(t['submitted']), matched_beijing=bj(t['arrival']),
                                                settled_beijing=bj(t['settled_at']), **t))
    assert set(verification) == set(metrics)
    with (OUT / 'trades.csv').open('w', newline='', encoding='utf-8-sig') as f:
        writer = csv.DictWriter(f, fieldnames=baseline_trades[0])
        writer.writeheader()
        writer.writerows(baseline_trades)
    (OUT / 'results.json').write_text(json.dumps(dict(initial_balance=1000, fixed_budget=20,
        market_coverage=previous['periods'], runs=metrics), indent=2, ensure_ascii=False) + '\n')
    return metrics, verification


def render(results, checks):
    lines = [
        '# BTC 主账户回测 · 本金 $1,000，每笔 $20',
        '',
        '每个账户在每段历史开始时单独存入 $1,000 模拟资金，之后按余额连续交易。每笔委托固定预留 $20，实际扣款包括手续费，盘口只允许部分成交时按买到的份额扣款。两种策略都持有到官方结算。',
        '',
        '| UTC 日期 | 策略 | 已结笔数 | 胜率 | 手续费 | 扣费净盈亏 | 收益率 | 期末资金 | 最大已实现回撤 |',
        '|---|---|---:|---:|---:|---:|---:|---:|---:|']
    for period, label in PERIODS.items():
        for account, name in ACCOUNTS.items():
            s = results[f'{period}-{account}-1s']
            lines.append(f"| {label} | {name} | {s['n']} | {s['hit']:.2%} | ${s['fees']:,.2f} | "
                         f"{money(s['net'])} | {s['net']/1000:+.2%} | ${s['cash']:,.2f} | ${s['dd']:,.2f} |")
    lines += ['', '主表使用 1 秒最低到达延迟和各账户原有的滚动 24 小时风控额度。主账户额度为 $300，优化版为 $100，两者最多同时承担两笔持仓或在途委托。最大已实现回撤从已结算账户资金的前期高点计算。各窗口结束时全部成交均已结算，回款已入账。',
              '', '## 逐日扣费净盈亏', '',
              '| UTC 开仓日 | 主账户 | 优化版 |', '|---|---:|---:|']
    for period in PERIODS:
        a, b = (results[f'{period}-{key}-1s'] for key in ACCOUNTS)
        for day in sorted(set(a['daily']) | set(b['daily'])):
            entries = [f"{money(s['daily'].get(day,0))}（{s['daily_trade_count'][day]} 笔）" for s in (a,b)]
            lines.append('| ' + ' | '.join((day, *entries)) + ' |')
    lines += ['', '## 执行延迟与风控对照', '',
              '| 账户条件 | 10/29–10/31 扣费净盈亏 | 11/25–11/29 扣费净盈亏 |', '|---|---:|---:|']
    for label, case in [('主账户，最低延迟 3 秒', 'main20-3s'),
                        ('优化版，最低延迟 3 秒', 'opt20-3s'),
                        ('主账户，滚动亏损额度 $100，最低延迟 1 秒', 'main20-loss100-1s'),
                        ('优化版，滚动亏损额度 $100，最低延迟 1 秒', 'opt20-1s')]:
        amounts = [money(results[f'{p}-{case}']['net']) for p in PERIODS]
        lines.append('| ' + ' | '.join((label, *amounts)) + ' |')
    base_count = sum(results[f'{p}-{s}-1s']['n'] for p in PERIODS for s in ACCOUNTS)
    worst = max(c['max_trade_difference'] for c in checks.values())
    lines += ['', '## 行情和核验', '',
              '- 北京时间两个窗口分别为 10 月 29 日 08:00 至 11 月 1 日 08:00，以及 11 月 25 日 08:00 至 11 月 30 日 08:00。每个窗口内资金跨天连续使用。',
              '- 两个窗口使用上次冻结的行情。10 月可以重建多档盘口，有 718/864 个市场具备可用双边盘口和参考价。11 月有 1,434/1,440 个，归档仅覆盖买卖一档。成交使用委托到达时可见数量的 50%，逐档计算历史手续费，过期或不满足限价的委托按原规则处理。',
              '- 回放调用项目的原策略和 Paper 执行引擎。结算按官方结果收到的时间入账，盈利回款等待 60 秒后可以再用。各场官方回执、手续费和市场标识均取自各自历史窗口。预检与提交复查共用当时的盘口，真实网络往返耗时缺少归档。',
              f'- OutcomeTick 按原限价与成交份额独立复核主表 {base_count:,} 笔，含延迟和同风控对照共 {sum(c["fills"] for c in checks.values()):,} 笔。单笔净盈亏与独立复算的最大差额为 ${worst:.8f}。',
              '', '[资金曲线](equity.png) · [主表逐笔成交](trades.csv) · [汇总数据](results.json) · [逐笔复核结果汇总](framework-check.json)',
              '', '在仓库根目录复现本次结果。', '', '```sh',
              'R=reports/btc-main-pair-20261130',
              'for period in oct nov; do',
              '  for strategy in main20 opt20; do',
              '    for delay in 1 3; do',
              '      PYTHONPATH=src python3.11 "$R/replay.py" "$period" "$strategy" --initial-balance 1000 --delay "$delay"',
              '    done', '  done',
              '  PYTHONPATH=src python3.11 "$R/replay.py" "$period" main20 --initial-balance 1000 --daily-loss-limit 100',
              'done',
              'data/backtest-cache/replay-venv/bin/python "$R/framework.py" --result-dir "$R/capital-1000"',
              'python3.11 "$R/funding_report.py"',
              'data/backtest-cache/replay-venv/bin/python "$R/plot.py" --result-dir "$R/capital-1000"', '```']
    (OUT / 'README.md').write_text('\n'.join(lines) + '\n')


if __name__ == '__main__':
    render(*summarize())
