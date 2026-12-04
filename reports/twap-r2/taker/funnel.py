"""Count the decision and execution gates of the pre-registered outcome models."""
import argparse
from collections import Counter
import json
from pathlib import Path

from polybot2other.twap_ledger import TwapLedger
import research


class CountLedger(TwapLedger):
    instances = []

    def __init__(self,*args):
        super().__init__(*args)
        self.counts = Counter()
        self.starts = set()
        self.instances.append(self)

    def observe(self,market,books,model,now):
        super().observe(market,books,model,now)
        row = self.db.execute('SELECT decision,pending FROM rounds WHERE slug=?',(market['slug'],)).fetchone()
        if not row or not row['decision']:
            return
        data = json.loads(row['decision'])
        if model.get('p_up') is not None:
            self.counts['model_frames']+=1
        if data['action']=='BUY' or (row['pending'] and json.loads(row['pending'])['action']=='BUY'):
            self.counts['buy_edge_frames']+=1
        if row['pending']:
            pending = json.loads(row['pending'])
            if pending['action']=='BUY':
                self.starts.add((market['slug'],pending['at']))
        if data['reason']=='到达时原委托限价或最低份额无法满足':
            self.counts['arrival_limit_or_minimum_failed']+=1
        if data['action']=='BUY':
            self.counts['buys']+=1


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('cache',type=Path)
    args=parser.parse_args()
    research.TwapLedger=CountLedger
    research.run(args.cache,research.ARMS)
    result={key:{**b.counts,'distinct_buy_intents':len(b.starts)} for key,b in zip(research.ARMS,CountLedger.instances)}
    (research.HERE/'funnel.json').write_text(json.dumps(result,indent=2)+'\n')
    print(result)
