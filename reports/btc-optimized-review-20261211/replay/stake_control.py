"""在逐帧回放中独立复核固定减半仓位，给两组相同的初始资金。"""
import argparse
import gzip
import json
from december_replay import December
from review import HERE,October,November,Replay,summarize

parser=argparse.ArgumentParser()
parser.add_argument('period',choices=('oct','nov','dec'))
parser.add_argument('delay',type=int,choices=(1,3))
parser.add_argument('--stake',type=float,default=10)
parser.add_argument('--initial',type=float,default=1000)
args=parser.parse_args()
source={'oct':October,'nov':November,'dec':December}[args.period]()
sim=Replay(source,'MAIN_OPTIMIZED',args.stake,100,args.delay,initial_balance=args.initial)
result=sim.run()
stats=summarize(result)
tag=f'{args.period}-cash{args.initial:g}-stake{args.stake:g}-{args.delay}s'
stats.update(period=args.period,delay=args.delay,scenario='fixed_stake',initial=args.initial,stake=args.stake)
(HERE/f'{tag}.json').write_text(json.dumps(stats,ensure_ascii=False,indent=2))
print(tag,stats)
