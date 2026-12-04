"""Replay only the requested UTC+8 round cohort into a local scratch file."""
from argparse import ArgumentParser
from bisect import bisect_left,bisect_right
from datetime import datetime
from pathlib import Path
import pickle
from polybot2other.split_direction import MAX_AGE_MS
from polybot2other.twap_feed import MINUTE,SIGMA_CHANGES,forecast
from replay_twap import BOOKS,FLAGS,SPOT,load_events,load_spot

START=int(datetime.fromisoformat('2026-11-24T00:00:00+08:00').timestamp())
CUT=int(datetime.fromisoformat('2026-11-27T00:00:00+08:00').timestamp())
END=int(datetime.fromisoformat('2026-11-29T00:00:00+08:00').timestamp())


def prepare(phase):
    first,last=(START,CUT) if phase=='dev' else (CUT,END)
    markets,events=load_events(BOOKS)
    stamps,ticks=load_spot(SPOT,FLAGS)
    markets={slug:m for slug,m in markets.items() if first<=m['start']<last}
    records=[]
    for at,kind,slug,payload in events:
        if slug not in markets or at>=last*1000:
            continue
        market=markets[slug]
        if kind:
            records.append((at,kind,slug,payload))
            continue
        if at-market['start']*1000>=60000:
            continue
        strike,pair=payload
        left=bisect_left(stamps,at-(SIGMA_CHANGES+1)*MINUTE-2*MAX_AGE_MS)
        right=bisect_right(stamps,at)
        model=forecast(strike,market['end'],at,ticks[left:right])
        records.append((at,kind,slug,(model.get('p_up'),model.get('as_of_ms'),pair)))
    return markets,records

if __name__=='__main__':
    parser=ArgumentParser()
    parser.add_argument('phase',choices=['dev','test'])
    parser.add_argument('output',type=Path)
    args=parser.parse_args()
    if args.phase=='test':
        import json
        if not json.loads(Path(__file__).with_name('lock.json').read_text())['selected']:
            raise SystemExit('No profitable dev rules were locked')
    with args.output.open('wb') as f:
        pickle.dump(prepare(args.phase),f)
