"""Record the durable ledger's actual intent creation and closure triggers without modifying its rules."""
from collections import Counter
from datetime import datetime,timezone
import json
from pathlib import Path

import replay as fixed
import replay_twap as data

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[2]
original=fixed.engine.TwapLedger
output={}
for window,source,fee,utc in (
    ('forward',HERE/'forward',.05,False),
    ('oct36',ROOT/'data/backtest-cache/twap-r2/october',.01,True),
):
    fixed.BOOKS=source/'direction-input.jsonl.gz';fixed.SPOT=source/'spot.csv.gz';fixed.FLAGS=source/'snapshot-ms.csv.gz'
    fixed.HERE=HERE/window;data.FEE_RATE=fee
    fixed.WINDOWS['test']=('2026-10-29','2026-10-31') if utc else ('2026-11-28','2026-11-29')
    fixed.local_time=(lambda ms:datetime.fromtimestamp(ms/1000,timezone.utc).strftime('%Y-%m-%d %H:%M')) if utc else data.local_time
    events,_=fixed.prepare('test')
    for scenario in fixed.SCENARIOS:
        sent=set();markets=set();closures=Counter();outstanding={};decisions=[]
        class Tracked(original):
            def observe(self,market,books,model,at):
                slug=market['slug'];before=outstanding.get(slug)
                super().observe(market,books,model,at)
                row=self.db.execute('select pending,decision from rounds where slug=?',(slug,)).fetchone()
                if not row:return
                intent=json.loads(row[0]) if row[0] else None
                decision=json.loads(row[1]); key=(slug,intent['at']) if intent else None
                if key and key not in sent:
                    sent.add(key);markets.add(slug)
                if before and before!=key:
                    reason='前次意向超过10秒有效期' if at-before[1]>fixed.engine.INTENT_TTL_MS else decision['reason']
                    closures[reason]+=1
                    decisions.append(dict(slug=slug,intent_ms=before[1],at=at,reason=reason))
                if key:outstanding[slug]=key
                else:outstanding.pop(slug,None)
        fixed.engine.TwapLedger=Tracked
        result,_=fixed.simulate(events,'L1',scenario)
        output[window+'-'+scenario]=dict(buy_count=result['entries'],distinct_intent_markets=len(markets),intents=len(sent),
            observed_closures=closures,unobserved_at_end=len(outstanding),decisions=decisions)
fixed.engine.TwapLedger=original
(HERE/'order-audit.json').write_text(json.dumps(output,ensure_ascii=False,indent=2)+'\n')
