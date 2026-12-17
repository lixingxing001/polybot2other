"""按提交前信号过滤前一分钟的小幅预测；候选允许在之后重新尝试入场。"""
import argparse
from collections import defaultdict
import gzip
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'replay'))
from december_replay import December
from review import October, November, Replay, Signal, summarize


def add_early_margin_gate(sim, only_early=False):
    base = sim.engine.signals.evaluate

    def evaluate(strategy, rule, market, reference, quotes, at, info, *, market_input=None):
        signal, limit = base(strategy, rule, market, reference, quotes, at, info, market_input=market_input)
        early = at - market.started_at < 60
        if signal.side in ('Up', 'Down'):
            if early and abs(signal.move_bps) < 5:
                return Signal('BTC', 'NO_TRADE', 0, 0, 0, '首分钟预测结算位置离开盘线不足5个基点'), None
            if only_early and not early:
                return Signal('BTC', 'NO_TRADE', 0, 0, 0, '首分钟强方向候选观察期结束'), None
        return signal, limit

    sim.engine.signals.evaluate = evaluate


def round_stats(trades):
    markets = defaultdict(list)
    for t in sorted(trades, key=lambda t: (t['submitted'], t['id'])):
        markets[t['round_id']].append(t)
    outcomes = [sum(t['pnl'] for t in ts)>0 for ts in markets.values()]
    return {'rounds': len(markets), 'first_correct': sum(ts[0]['side']==ts[0]['winner'] for ts in markets.values()),
            'net_positive': sum(outcomes)}


if __name__ == '__main__':
    args = argparse.ArgumentParser()
    args.add_argument('period', choices=('oct', 'nov', 'dec'))
    args.add_argument('delay', type=int, choices=(1,3))
    args.add_argument('--only-early',action='store_true')
    arg = args.parse_args()
    source = {'oct':October,'nov':November,'dec':December}[arg.period]
    sim = Replay(source(), 'MAIN_OPTIMIZED', 20, 100, arg.delay, initial_balance=1000)
    add_early_margin_gate(sim,arg.only_early)
    result = sim.run()
    stats = summarize(result)
    stats.update(round_stats(result['trades']))
    old_path = HERE.parent / 'replay' / f'{arg.period}-baseline-{arg.delay}s-trades.json.gz'
    if old_path.exists():
        with gzip.open(old_path, 'rt') as f:
            old_trades=json.load(f)
        old = json.loads((HERE.parent/'replay'/f'{arg.period}-baseline-{arg.delay}s.json').read_text())
    else:
        source_path = HERE.parents[1]/'btc-main-pair-20261130'/'capital-1000'/f'{arg.period}-opt20-{arg.delay}s.json.gz'
        with gzip.open(source_path, 'rt') as f:
            stored = json.load(f)
        old_trades = stored['trades']
        old = summarize(stored)
    old.update(round_stats(old_trades))
    experiment = 'early_strong_only' if arg.only_early else 'early_weak_gate'
    tag=f'market-replay-{arg.period}-{arg.delay}s'+('-early-only' if arg.only_early else '')
    (HERE/f'{tag}.json').write_text(json.dumps({'original':old,experiment:stats},ensure_ascii=False,indent=2))
    with gzip.open(HERE/f'{tag}-trades.json.gz','wt') as f:
        json.dump(result['trades'],f)
    print(tag,[(a['rounds'],a['first_correct'],a['trades'],a['wins'],round(a['net'],2),round(a['realized_drawdown'],2)) for a in (old,stats)])
