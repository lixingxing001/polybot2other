"""用独立的 40 美元模拟账本连续回放 BTC 候选的小额试运行参数。"""
from dataclasses import replace
import json
import sys

from continuous_pnl import HERE, RecordedPeriods, Replay, Signal, direction_evidence, summarize


def run(delay, depth):
    source = RecordedPeriods()
    sim = Replay(source, 'MAIN_OPTIMIZED', 4, 8, delay, initial_balance=40.)
    sim.rule['max_open_trades'] = 1
    sim.engine.policy = replace(sim.engine.policy, depth_fraction=depth)
    original = sim.engine.signals.evaluate

    def evaluate(strategy, rule, market, reference, quotes, at, info, *, market_input=None):
        signal, limit = original(strategy, rule, market, reference, quotes, at, info, market_input=market_input)
        if signal.side not in ('Up', 'Down') or limit is None:
            return signal, limit
        evidence = direction_evidence(source, reference, market, signal.side, at)
        if evidence['momentum_aligned'] and not evidence['settled_average_aligned'] and evidence['twap_distance_bps'] != 0:
            return signal, limit
        return Signal('BTC', 'NO_TRADE', 0, 0, 0, '等待现价与慢均价满足条件'), None

    sim.engine.signals.evaluate = evaluate
    result = sim.run()
    summary = summarize(result)
    periods = {name: {'trades': 0, 'wins': 0, 'net': 0.} for name, _ in source.periods}
    by_submission = sorted(result['trades'], key=lambda t: t['submitted'])
    for earlier, later in zip(by_submission, by_submission[1:]):
        assert earlier['settled_at'] <= later['submitted']
    for trade in by_submission:
        assert 0 < trade['stake'] <= 4.000001 and trade['status'] == 'SETTLED'
        group = periods[source.period_for[trade['round_id']]]
        group['trades'] += 1
        group['wins'] += trade['payout'] > 0
        group['net'] += trade['pnl']
    assert abs(summary['ending_cash'] - 40 - sum(t['pnl'] for t in by_submission)) < .0002
    summary.update(initial=40., stake_cap=4., rolling_loss_budget=8., max_open_trades=1,
                   delay=delay, depth_fraction=depth, periods=periods)
    target = HERE / f'live-pilot-{delay}s-depth{int(depth * 100)}.json'
    target.write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    print(target.name, summary['trades'], summary['wins'], summary['net'], summary['realized_drawdown'], periods)


if __name__ == '__main__':
    run(int(sys.argv[1]), float(sys.argv[2]))
