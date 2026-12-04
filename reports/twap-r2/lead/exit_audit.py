"""Wins, losses, realized cash-flow types and same-entry hold-to-settlement control."""
from collections import defaultdict
import json
from pathlib import Path

from october import attribution
import replay as fixed

here = Path(__file__).resolve().parent
out = {}
for window in ('train','test'):
    events, _ = fixed.prepare(window)
    dates = {m['slug']:day for _,m,day,*_ in events}
    for scenario in fixed.SCENARIOS:
        summary, rows = fixed.simulate(events,'L1',scenario)
        info = attribution(rows,events)
        per_day = defaultdict(list)
        for trade in rows:
            per_day[dates[trade['slug']]].append(trade)
        out[window+'-'+scenario] = {
            'entries':summary['entries'], 'net':summary['realized'], **info,
            'daily':{d:attribution(rr,events) for d,rr in per_day.items()}}
(here/'exit-audit.json').write_text(json.dumps(out,ensure_ascii=False,indent=2)+'\n')
