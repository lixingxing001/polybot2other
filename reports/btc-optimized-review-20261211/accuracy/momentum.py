"""验证原策略是否容易在短期方向或已发布 TWAP 尚未确认时判错。"""
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
import gzip
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'replay'))
from december_replay import December
from review import ARCHIVE, November, October, Replay, Signal, fingerprint, summarize
from polybot2other.optimized_reference import SPOT, TWAP
from polybot2other.optimized_plus import momentum30_context
from momentum_extra import Extra


def direction_evidence(source, reference, market, side, at):
    latest = reference['latest']
    sign = 1 if side == 'Up' else -1
    spot = latest[SPOT]
    twap = latest[TWAP]
    assert all(0 <= t['source_ms'] <= at * 1000 + 1e-4 and t['received_ms'] <= at * 1000 + 1e-4 for t in (spot, twap))
    history = source.history
    cutoff = min(at * 1000,spot['source_ms'])
    left = bisect_left(history.stamps,cutoff-35000)
    right = bisect_right(history.stamps,cutoff)
    # 现价来源时间和实际接收时间均在决策前。生产函数也检查锚点陈旧和报价断档。
    points = [(s,p,r) for s,r,p in history.rows[left:right] if r <= at * 1000]
    motion = momentum30_context(points,decision_at=at,forecast_source_ms=spot['source_ms'])
    momentum = motion['momentum_30_bps']
    return dict(momentum_bps=momentum, momentum_aligned=motion['momentum_available'] and sign*momentum>0,
                settled_average_aligned=sign*(twap['price']-market.target_price)>0,
                twap_distance_bps=10000*(twap['price']/market.target_price-1),confidence_source_ms=spot['source_ms'])


def run(period, delay, mode):
    source = {'oct':October, 'nov':November, 'dec':December, 'extra':Extra}[period]()
    sim = Replay(source, 'MAIN_OPTIMIZED',20,100,delay,initial_balance=1000)
    base_evaluate = sim.engine.signals.evaluate
    snapshots = {}
    first_calls = {}

    def guarded(strategy,rule,market,reference,quotes,at,info,*,market_input=None):
        signal, ceiling = base_evaluate(strategy,rule,market,reference,quotes,at,info,market_input=market_input)
        if signal.side not in ('Up','Down') or ceiling is None:
            return signal,ceiling
        e = direction_evidence(source,reference,market,signal.side,at)
        snapshots[(market.round_id,signal.side,at)] = e
        if mode=='confirm' and not (e['momentum_aligned'] and e['settled_average_aligned']):
            return Signal('BTC','NO_TRADE',0,0,0,'现价 30 秒涨跌与已发布 TWAP 未同时确认方向'),None
        # 原账本关联后发现的探索规则，慢均价仍处目标另一侧时检验首次方向移动。
        if mode=='crossing' and not (e['momentum_aligned'] and not e['settled_average_aligned'] and e['twap_distance_bps']!=0):
            return Signal('BTC','NO_TRADE',0,0,0,'等待现价已与信号同向、慢均价仍在目标另一侧'),None
        # 只记录决策信息，结算标签在回放完成后才用于统计。信号可以完全没有成交。
        first_calls.setdefault(market.round_id,dict(side=signal.side,at=at))
        return signal,ceiling

    sim.engine.signals.evaluate=guarded
    result=sim.run()
    summary=summarize(result)
    if mode=='original' and period!='extra':
        if period in ('oct','nov'):
            path=ARCHIVE / 'capital-1000'/f'{period}-opt20-{delay}s.json.gz'
            with gzip.open(path,'rt') as f:
                expected=json.load(f)['trades']
        else:
            path=HERE.parent/'replay'/f'{period}-baseline-{delay}s-trades.json.gz'
            with gzip.open(path,'rt') as f:
                expected=json.load(f)
        assert fingerprint(expected)==fingerprint(result['trades']),path
    groups = {}
    evidence=[]
    for t in result['trades']:
        e=snapshots[(t['round_id'],t['side'],t['submitted'])]
        if mode=='confirm':
            assert e['momentum_aligned'] and e['settled_average_aligned']
        if mode=='crossing':
            assert e['momentum_aligned'] and not e['settled_average_aligned'] and e['twap_distance_bps']!=0
        y=int(t['side']==t['winner'])
        assert y==int(t['payout']>0)
        key = f"motion={int(e['momentum_aligned'])}/twap={int(e['settled_average_aligned'])}"
        g=groups.setdefault(key,Counter())
        g.update({'n':1,'wins':y,'net':t['pnl'],'missing_momentum':int(e['momentum_bps'] is None)})
        evidence.append(dict(period=period,delay=delay,round=t['round_id'],side=t['side'],at=t['submitted'],
                             winner=t['winner'],correct=y,pnl=t['pnl'],**e))
    unique={}
    for t in evidence:
        unique.setdefault(t['round'],t)
    summary.update(mode=mode,period=period,delay=delay,first_market_wins=sum(t['correct'] for t in unique.values()),
                   unique_markets=len(unique),first_signal_markets=len(first_calls),
                   first_signal_wins=sum(s['side']==source.markets[m].winner for m,s in first_calls.items()),
                   groups=groups)
    name=f'momentum-{period}-{delay}s-{mode}'
    (HERE/f'{name}.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n')
    with gzip.open(HERE/f'{name}-evidence.json.gz','wt') as f:
        json.dump(evidence,f)
    print(name,summary['wins'],summary['trades'],summary['net'],flush=True)

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('period',choices=('oct','nov','dec','extra'))
    parser.add_argument('delay',type=int,choices=(1,3))
    parser.add_argument('mode',choices=('original','confirm','crossing'))
    args=parser.parse_args()
    run(args.period,args.delay,args.mode)
