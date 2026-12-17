"""离线候选：同一方向需两次独立报价确认，硬限价不超过 60 美分。"""
import argparse
import gzip
import json
from review import HERE, November, October, Replay, Signal, summarize


def add_confirmation(sim):
    original = sim.engine.signals.evaluate
    observation = None

    def wait(reason):
        return Signal('BTC', 'NO_TRADE', 0, 0, 0, reason), None

    def evaluate(strategy, rule, market, reference, quotes, at, info, *, market_input=None):
        nonlocal observation
        signal, ceiling = original(strategy,rule,market,reference,quotes,at,info,market_input=market_input)
        if signal.side not in ('Up','Down') or signal.entry_price > .60 or ceiling is None:
            observation = None
            return wait('未达到候选价格或方向条件')
        q = quotes[signal.side]
        stamp = (q['source_ms'],q['received_ms'])
        key = market.round_id, signal.side
        if not observation or observation['key'] != key or at-observation['last'] > 5:
            observation = dict(key=key, first=at, last=at, stamp=stamp, ready=False)
        else:
            observation['last'] = at
            if at-observation['first'] >= 2 and all(a>b for a,b in zip(stamp,observation['stamp'])):
                observation['ready']=True
        if not observation['ready']:
            return wait('等待连续两次同方向报价')
        return signal, min(.60,ceiling)

    sim.engine.signals.evaluate = evaluate


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('period',choices=('oct','nov'))
    p.add_argument('delay',type=int,choices=(1,3))
    args=p.parse_args()
    replay=Replay(October() if args.period=='oct' else November(),'MAIN_OPTIMIZED',20,100,args.delay,initial_balance=1000)
    add_confirmation(replay)
    result=replay.run()
    assert all(t['limit']<=.60 for t in result['trades'])
    stats=summarize(result)
    stats.update(period=args.period,delay=args.delay,scenario='confirmed_price',depth_fraction=.5)
    tag=f'{args.period}-confirmed_price-{args.delay}s'
    (HERE/f'{tag}.json').write_text(json.dumps(stats,ensure_ascii=False,indent=2))
    with gzip.open(HERE/f'{tag}-trades.json.gz','wt') as f:
        json.dump(result['trades'],f)
    print(tag,stats)
