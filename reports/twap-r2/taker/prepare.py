"""Cache the chosen window in memory-independent local scratch; do not fit or score other windows."""
import argparse, pickle
from datetime import datetime
from pathlib import Path
from features import prepare
from replay_twap import BOOKS,load_events

CUT=int(datetime.fromisoformat('2026-11-27T00:00:00+08:00').timestamp())
if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('window',choices=['dev','validation'])
    parser.add_argument('cache',type=Path);args=parser.parse_args()
    lo,hi=(0,CUT) if args.window=='dev' else (CUT,10**10)
    markets,events=load_events(BOOKS)
    records=prepare(markets,events,lo,hi)
    rows={s:m for s,m in markets.items() if lo<=m['start']<hi}
    labels=[x for x in events if x[1] and x[2] in rows and x[0]<hi*1000]
    with args.cache.open('wb') as f:pickle.dump((rows,labels,records),f)
    print(args.window,len(records),'decision frames')
