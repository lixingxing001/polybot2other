"""仅在结算所用 60 秒均价已有部分观测时预测，检验命中率与买价。"""
import json,sys
from pathlib import Path
from dataclasses import replace
from momentum import HERE,Replay,October,November,December,summarize
from momentum_extra import Extra
from forward_replay import Forward

def run(period,delay):
    data={'oct':October,'nov':November,'dec':December,'extra':Extra,'forward':Forward}[period]()
    sim=Replay(data,'MAIN_OPTIMIZED',20,100,delay,initial_balance=1000)
    engine=sim.engine.signals
    # 留足20秒提交确认，最多买到80美分；费用与限价仍走原执行器，考察期内参数固定。
    engine.settings=replace(engine.settings,max_time_left_seconds=45,min_time_left_seconds=20,
                            min_confidence=.80,max_entry_price=.80)
    r=sim.run();s=summarize(r);first={}
    for t in r['trades']:
        left=int(t['round_id'].rsplit('-',1)[1])+300-t['submitted']
        assert 20<=left<=45 and t['limit']<=.800001 and t['confidence']>=.799999
        first.setdefault(t['round_id'],t)
    s.update(unique_markets=len(first),first_market_wins=sum(t['side']==t['winner'] for t in first.values()))
    (HERE/f'late-{period}-{delay}s.json').write_text(json.dumps(s))
    print(period,delay,s['first_market_wins'],s['unique_markets'],s['net'],s['realized_drawdown'])
if __name__=='__main__':run(sys.argv[1],int(sys.argv[2]))
