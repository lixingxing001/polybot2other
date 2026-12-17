"""对在开发段冻结的市场共识阈值重新模拟实际出单。"""
import argparse
import json
from pathlib import Path
import sys

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent/'replay'))
from december_replay import December
from review import October,November,Replay,Signal,summarize


def guard(sim,mode,threshold):
    source_evaluate=sim.engine.signals.evaluate
    def evaluate(strategy, rule, market, reference, quotes, at, info, *, market_input=None):
        signal,limit=source_evaluate(strategy,rule,market,reference,quotes,at,info,market_input=market_input)
        if signal.side in ('Up','Down'):
            score=signal.entry_price if mode=='book_70' else signal.entry_price-signal.confidence
            if score+1e-10<threshold:
                return Signal('BTC','NO_TRADE',0,0,0,'行情确认条件未满足'),None
        return signal,limit
    sim.engine.signals.evaluate=evaluate


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('period',choices=('oct','nov','dec'))
    p.add_argument('delay',choices=(1,3),type=int)
    args=p.parse_args()
    params=json.loads((HERE/'validation_accuracy.json').read_text())['rules']
    for mode in ('book_70','small_disagreement_70'):
        source={'oct':October,'nov':November,'dec':December}[args.period]()
        sim=Replay(source, 'MAIN_OPTIMIZED',20,100,args.delay,initial_balance=1000)
        guard(sim,mode,params[mode]['threshold'])
        result=sim.run()
        out=summarize(result)
        head={}
        for t in sorted(result['trades'],key=lambda t:t['submitted']):
            head.setdefault(t['round_id'],t)
        out.update(first_markets=len(head),first_wins=sum(t['payout']>0 for t in head.values()),condition=mode)
        (HERE/f'validation_replay_{args.period}_{args.delay}_{mode}.json').write_text(json.dumps(out,indent=2))
        print(args.period,args.delay,mode,out,flush=True)
