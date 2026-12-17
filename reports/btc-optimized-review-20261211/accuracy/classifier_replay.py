"""冻结模型在市场历史中逐帧决定是否等待；同一局之后仍可出现新的有效信号。"""
import json,sys
from pathlib import Path
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent/'replay'))
from december_replay import December
from review import October,November,Replay,Signal,summarize
from signal_features import values,predict

def run(period,delay):
    m=json.loads((HERE/'classifier.json').read_text())
    sim=Replay({'nov':November,'dec':December}[period](),'MAIN_OPTIMIZED',20,100,delay,initial_balance=1000)
    original=sim.engine.signals.evaluate
    def evaluate(strategy,rule,market,ref,quotes,at,info,*,market_input=None):
        signal,limit=original(strategy,rule,market,ref,quotes,at,info,market_input=market_input)
        if signal.side not in ('Up','Down'):return signal,limit
        last=ref['latest'];s=last['price.crypto'];tw=last['price.crypto.twap']
        spots=sim.source.history.points('price.crypto',s['source_ms']-120000,s['source_ms'])
        x=values(spots,tw['price'],market.target_price,signal.side,signal.entry_price,signal.confidence,signal.move_bps,at-market.started_at)
        if x is not None and predict(x,m)>=m['threshold']:return signal,limit
        return Signal('BTC','NO_TRADE',0,0,0,'等待达到历史方向命中率门槛'),None
    sim.engine.signals.evaluate=evaluate
    r=sim.run();out=summarize(r)
    first={}
    for t in sorted(r['trades'],key=lambda t:(t['submitted'],t['id'])):
        first.setdefault(t['round_id'],t)
    out.update(first_markets=len(first),first_correct=sum(t['side']==t['winner'] for t in first.values()),days={})
    for t in first.values():
        from datetime import datetime,timezone
        day=datetime.fromtimestamp(t['submitted'],timezone.utc).date().isoformat()
        pair=out['days'].setdefault(day,[0,0]);pair[0]+=int(t['side']==t['winner']);pair[1]+=1
    (HERE/f'classifier-{period}-{delay}s.json').write_text(json.dumps(out))
    print(period,delay,out)
if __name__=='__main__':run(sys.argv[1],int(sys.argv[2]))
