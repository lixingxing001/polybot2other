"""Give each separate November UTC day its own $100 starting wallet as a path-dependence check."""
import gzip
import json
import sys
from inputs import HERE,November
from replay import Replay


if __name__=='__main__':
    scenario=sys.argv[1]
    name,stake,loss={'main20':('MAIN',20,300),'main10':('MAIN',10,100),'opt10':('MAIN_OPTIMIZED',10,100)}[scenario]
    source=November()
    all_markets=source.markets
    starts=sorted({m.start//86400 for m in all_markets.values()})
    outputs={}
    for day in starts:
        source.markets={k:v for k,v in all_markets.items() if v.start//86400==day}
        result=Replay(source,name,stake,loss,1).run()
        outputs[day]=[len(result['trades']),result['realized'],result['cash']]
    (HERE/f'nov-{scenario}-days.json').write_text(json.dumps(outputs,indent=2)+'\n')
    print(scenario,outputs)
