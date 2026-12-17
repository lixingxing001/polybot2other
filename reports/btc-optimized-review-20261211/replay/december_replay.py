"""12 月独立盘口复验。候选定义引用此前冻结的实现。"""
from collections import defaultdict
import gzip
import json
import sys

from confirmed_price import add_confirmation
from review import HERE, Replay, apply_gate, summarize
from inputs import Contract, History, November, read


class December(November):
    def __init__(self):
        contracts=json.loads((HERE/'dec-official.json').read_bytes())
        self.markets={}
        for slug,condition,up,down,winner,receipt in read(HERE/'dec-labels.jsonl.gz'):
            cc,tokens,official,rate,exponent,minimum=contracts[slug]
            start=int(slug.rsplit('-',1)[1])
            assert cc.lower()==condition.lower() and tokens==dict(Up=up,Down=down)
            assert official==winner and receipt>=start+300 and slug not in self.markets
            self.markets[slug]=Contract(start,condition,up,down,rate,exponent,minimum,winner,receipt)
        assert len(self.markets)==len(contracts)==864
        self.history=History(read(HERE/'dec-references.jsonl.gz'))
        self.observations=defaultdict(dict)
        for typ,slug,*values in read(HERE/'dec-frames.jsonl.gz'):
            m=self.markets[slug]
            if typ=='m':
                start,end,condition,up,down=values
                assert (start,end,condition.lower(),up,down)==(m.start,m.start+300,m.cond.lower(),m.up,m.down)
            elif m.start<=values[0]<m.start+300:
                prior=self.observations[slug].setdefault(values[0],values)
                assert prior==values


if __name__=='__main__':
    scenario=sys.argv[1]
    delay=int(sys.argv[2])
    assert scenario in ('baseline','ask60','confirmed_price') and delay in (1,3)
    sim=Replay(December(),'MAIN_OPTIMIZED',20,100,delay,initial_balance=1000)
    if scenario=='confirmed_price':
        add_confirmation(sim)
    else:
        apply_gate(sim,scenario)
    result=sim.run()
    if scenario=='confirmed_price':
        assert all(t['limit']<=.60 for t in result['trades'])
    s=summarize(result)
    tag=f'dec-{scenario}-{delay}s'
    s.update(scenario=scenario,period='dec',delay=delay,depth_fraction=.5)
    (HERE/f'{tag}.json').write_text(json.dumps(s,ensure_ascii=False,indent=2))
    with gzip.open(HERE/f'{tag}-trades.json.gz','wt') as f:
        json.dump(result['trades'],f)
    print(tag,s)
