"""测试先看到信号，再等待 60 秒复核的可交易结果。"""
from pathlib import Path
import sys,json
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent/'replay'))
from december_replay import December
from review import November,October,Replay,Signal,summarize
from polybot2other.optimized_reference import TWAP
def run(period,delay):
    src={'oct':October,'nov':November,'dec':December}[period]()
    sim=Replay(src,'MAIN_OPTIMIZED',20,100,delay,initial_balance=1000)
    orig=sim.engine.signals.evaluate;signals={}
    def entry(strategy,rule,market,ref,quotes,at,info,*,market_input=None):
        sig,limit=orig(strategy,rule,market,ref,quotes,at,info,market_input=market_input)
        if sig.side not in ('Up','Down') or limit is None:return sig,limit
        side,anchor=signals.setdefault(market.round_id,(sig.side,at))
        if at>=anchor+60 and sig.side==side and (1 if side=='Up' else -1)*(ref['latest'][TWAP]['price']-market.target_price)>0:
            return sig,limit
        return Signal('BTC','NO_TRADE',0,0,0,'首个方向信号满一分钟前继续观察'),None
    sim.engine.signals.evaluate=entry
    result=sim.run();out=summarize(result)
    first={}
    for t in result['trades']:
        assert t['submitted']>=signals[t['round_id']][1]+60
        first.setdefault(t['round_id'],t)
    out.update(markets_filled=len(first),first_correct=sum(t['side']==t['winner'] for t in first.values()))
    (HERE/f'wait-{period}-{delay}s.json').write_text(json.dumps(out))
    print(period,delay,out['first_correct'],len(first),round(out['net'],2))
if __name__=='__main__':run(sys.argv[1],int(sys.argv[2]))
