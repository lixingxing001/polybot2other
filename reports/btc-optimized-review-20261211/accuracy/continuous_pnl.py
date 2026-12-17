"""沿五段留存的 BTC 行情连续计算资金、滚动亏损额度和峰谷回撤。"""
from collections import Counter
from pathlib import Path
import argparse
import gzip
import json

from momentum import HERE, November, October, December, Extra, Replay, Signal, direction_evidence, summarize
from forward_replay import Forward


class RecordedPeriods:
    def __init__(self):
        self.periods = [(name, reader()) for name, reader in (
            ('oct', October), ('nov', November), ('extra', Extra), ('dec', December), ('forward', Forward))]
        self.markets = {}
        self.period_for = {}
        self.active = None
        for name, source in self.periods:
            assert self.markets.keys().isdisjoint(source.markets)
            self.markets.update(source.markets)
            self.period_for.update(dict.fromkeys(source.markets, name))

    @property
    def history(self):
        return self.active.history

    def stream(self):
        for _, self.active in self.periods:
            yield from self.active.stream()


def run(mode, delay):
    source = RecordedPeriods()
    sim = Replay(source, 'MAIN_OPTIMIZED', 20, 100, delay, initial_balance=1000.)
    assert sim.engine.policy.depth_fraction == .5
    if mode == 'crossing':
        base = sim.engine.signals.evaluate

        def evaluate(strategy, rule, market, reference, quotes, at, info, *, market_input=None):
            signal, limit = base(strategy, rule, market, reference, quotes, at, info, market_input=market_input)
            if signal.side not in ('Up', 'Down') or limit is None:
                return signal, limit
            e = direction_evidence(source, reference, market, signal.side, at)
            if e['momentum_aligned'] and not e['settled_average_aligned'] and e['twap_distance_bps'] != 0:
                return signal, limit
            return Signal('BTC', 'NO_TRADE', 0, 0, 0, '等待现价与慢均价满足入场条件'), None

        sim.engine.signals.evaluate = evaluate

    result = sim.run()
    out = summarize(result)
    first = {}
    period_trades = {p: [] for p, _ in source.periods}
    for trade in result['trades']:
        first.setdefault(trade['round_id'], trade)
        period_trades[source.period_for[trade['round_id']]].append(trade)
    out.update(delay=delay, mode=mode, initial_balance=1000, stake_budget=20,
               distinct_markets=len(first), correct_first=sum(t['side']==t['winner'] for t in first.values()))
    out['periods'] = {}
    for name, trades in period_trades.items():
        out['periods'][name] = dict(n=len(trades), wins=sum(t['payout']>0 for t in trades),
                                    net=round(sum(t['pnl'] for t in trades),6))
    # 首段须重现既有归档。相同结算时刻合并后独立重算峰谷回撤。
    saved = json.loads((HERE/f'momentum-oct-{delay}s-{mode}.json').read_text())
    assert out['periods']['oct']['n']==saved['trades'] and abs(out['periods']['oct']['net']-saved['net'])<.00001
    settlements = Counter()
    for tr in result['trades']:
        assert tr['status']=='SETTLED' and tr['settled_at']>=tr['opened_at']
        settlements[tr['settled_at']] += tr['pnl']
    equity = peak = 1000.
    drawdown = 0.
    for stamp in sorted(settlements):
        equity += settlements[stamp]
        peak = max(peak, equity)
        drawdown = max(drawdown, peak-equity)
    assert abs(out['ending_cash']-equity)<.0002 and abs(out['realized_drawdown']-drawdown)<.0002
    name = f'continuous-{mode}-{delay}s'
    (HERE/f'{name}.json').write_text(json.dumps(out,ensure_ascii=False,indent=2))
    with gzip.open(HERE/f'{name}-trades.json.gz','wt') as stream:
        json.dump(result['trades'],stream,separators=(',',':'))
    print(name, {k:out[k] for k in ('trades','wins','net','ending_cash','realized_drawdown','periods')})


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode',choices=('original','crossing'))
    parser.add_argument('delay',type=int,choices=(1,3))
    args=parser.parse_args()
    run(args.mode,args.delay)
