"""用已冻结的逐帧数据对比 BTC 优化版入场规则，不修改应用，不读取实时数据。"""

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import sys


HERE = Path(__file__).resolve().parent
ARCHIVE = HERE.parents[1] / 'btc-main-pair-20261130'
ROOT = HERE.parents[2]
sys.path[:0] = [str(ARCHIVE), str(ROOT / 'src')]

from inputs import November, October
from replay import Replay
from polybot2other.models import Signal


SCENARIOS = ('baseline', 'ask60', 'ask65', 'after60', 'first_direction')


def apply_gate(replay, scenario):
    if scenario == 'baseline':
        return
    evaluate = replay.engine.signals.evaluate
    ask_limit = {'ask60': 0.60, 'ask65': 0.65}.get(scenario)

    def guarded(strategy_id, rule, market, reference, quotes, at, info, *, market_input=None):
        if scenario == 'after60' and at < market.started_at + 60:
            return Signal('BTC', 'NO_TRADE', 0, 0, 0, '首分钟观察'), None
        signal, limit = evaluate(strategy_id, rule, market, reference, quotes, at, info, market_input=market_input)
        if signal.side not in ('Up', 'Down'):
            return signal, limit
        # 此上限仅针对决策时的卖一。委托按原规则允许一档限价缓冲，真实成交价可能略高。
        if ask_limit is not None and signal.entry_price > ask_limit:
            return Signal('BTC', 'NO_TRADE', 0, 0, 0, '卖一超出候选范围'), None
        if scenario == 'first_direction':
            prior = replay.store.conn.execute(
                'SELECT side FROM trades WHERE round_id=? ORDER BY id LIMIT 1', (market.round_id,)
            ).fetchone()
            if prior and prior[0] != signal.side:
                return Signal('BTC', 'NO_TRADE', 0, 0, 0, '本局已成交另一方向'), None
        return signal, limit

    # 初筛和委托提交前的二次核对都经过同一策略实例。
    replay.engine.signals.evaluate = guarded


def summarize(result):
    trades = result['trades']
    settled, daily = defaultdict(float), defaultdict(float)
    for trade in trades:
        settled[trade['settled_at']] += trade['pnl']
        opened_day = datetime.fromtimestamp(trade['opened_at'], timezone.utc).date().isoformat()
        daily[opened_day] += trade['pnl']
    equity = peak = result['initial_balance']
    drawdown = 0.
    for at in sorted(settled):
        equity += settled[at]
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    assert abs(equity - result['cash']) < .0002
    return dict(frames=result['frames'], markets=result['calendar_markets'], eligible_markets=result['ready_with_both_sides'],
                orders=result['orders'], trades=len(trades), wins=sum(t['payout'] > 0 for t in trades),
                fees=round(sum(t['fee'] for t in trades), 6), net=round(result['realized'], 6),
                ending_cash=round(result['cash'], 6), realized_drawdown=round(drawdown, 6),
                daily_pnl={day: round(net, 6) for day, net in sorted(daily.items())})


def fingerprint(trades):
    keys = ('round_id', 'side', 'submitted', 'opened_at', 'limit', 'stake', 'shares', 'settled_at', 'pnl')
    return [tuple(t[k] for k in keys) for t in trades]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('period', choices=('oct', 'nov'))
    parser.add_argument('scenario', choices=SCENARIOS)
    parser.add_argument('--delay', type=int, choices=(1, 3), default=1)
    parser.add_argument('--smoke', action='store_true')
    args = parser.parse_args()
    source = October() if args.period == 'oct' else November()
    simulation = Replay(source, 'MAIN_OPTIMIZED', 20, 100, args.delay, initial_balance=1000.)
    assert simulation.engine.policy.depth_fraction == .5
    apply_gate(simulation, args.scenario)
    result = simulation.run(2500 if args.smoke else None)
    summary = summarize(result)
    if args.smoke:
        print(summary, flush=True)
        return
    if args.scenario == 'baseline':
        archived = ARCHIVE / 'capital-1000' / f'{args.period}-opt20-{args.delay}s.json.gz'
        with gzip.open(archived, 'rt') as f:
            original = json.load(f)
        summary['matches_archived_trades'] = fingerprint(original['trades']) == fingerprint(result['trades'])
        summary['archived_result'] = summarize(original)
    summary.update(scenario=args.scenario, period=args.period, delay=args.delay, depth_fraction=.5)
    name = f'{args.period}-{args.scenario}-{args.delay}s'
    (HERE / f'{name}.json').write_text(json.dumps(summary, indent=2, ensure_ascii=False) + '\n')
    with gzip.GzipFile(str(HERE / f'{name}-trades.json.gz'), 'wb', mtime=0) as f:
        f.write(json.dumps(result['trades'], sort_keys=True, separators=(',', ':')).encode())
    print(name, summary, flush=True)


if __name__ == '__main__':
    main()
