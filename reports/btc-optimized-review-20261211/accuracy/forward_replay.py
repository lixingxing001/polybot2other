"""用冻结的 12 月 11 日盘口独立复验正在比较的跨线条件。"""
from collections import defaultdict
import json,gzip,sys
from pathlib import Path
from momentum import HERE, Replay, Signal, summarize, direction_evidence
from inputs import Contract, History, November, read
from forward_data import OUT,begin,end

class Forward(November):
    def __init__(self):
        official=json.loads((OUT/'dec-official.json').read_text())
        self.markets={}
        for slug,cond,up,down,winner,receipt in read(OUT/'dec-labels.jsonl.gz'):
            c,tokens,w,rate,exp,min_qty=official[slug]
            start=int(slug.rsplit('-',1)[1])
            assert (c.lower(),tokens,w)==(cond.lower(),dict(Up=up,Down=down),winner) and receipt>=start+300
            self.markets[slug]=Contract(start,cond,up,down,rate,exp,min_qty,winner,receipt)
        assert len(self.markets)==len(official)==(end-begin)//300
        self.history=History(read(OUT/'dec-references.jsonl.gz'))
        self.observations=defaultdict(dict)
        for kind,slug,*row in read(OUT/'dec-frames.jsonl.gz'):
            m=self.markets[slug]
            if kind=='m':
                assert (row[0],row[1],row[2].lower(),row[3],row[4])==(m.start,m.start+300,m.cond.lower(),m.up,m.down)
            elif m.start<=row[0]<m.start+300:
                assert self.observations[slug].setdefault(row[0],row)==row

def run(mode,delay):
    source=Forward(); sim=Replay(source,'MAIN_OPTIMIZED',20,100,delay,initial_balance=1000)
    orig=sim.engine.signals.evaluate
    def entry(strategy,rule,market,ref,quotes,at,info,*,market_input=None):
        sig,limit=orig(strategy,rule,market,ref,quotes,at,info,market_input=market_input)
        if mode=='original' or sig.side not in ('Up','Down') or limit is None:return sig,limit
        e=direction_evidence(source,ref,market,sig.side,at)
        if e['momentum_aligned'] and not e['settled_average_aligned'] and e['twap_distance_bps']!=0:return sig,limit
        return Signal('BTC','NO_TRADE',0,0,0,'等待价格先动'),None
    sim.engine.signals.evaluate=entry
    res=sim.run();s=summarize(res)
    first={}
    for t in res['trades']:
        first.setdefault(t['round_id'],t)
    s.update(unique_markets=len(first),first_market_wins=sum(t['side']==t['winner'] for t in first.values()))
    (OUT/f'result-{mode}-{delay}s.json').write_text(json.dumps(s))
    print(mode,delay,s)
if __name__=='__main__':run(sys.argv[1],int(sys.argv[2]))
