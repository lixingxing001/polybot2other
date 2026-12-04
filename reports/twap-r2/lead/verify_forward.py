"""Check the shipped LeadLedger against the frozen research engine's normal fills."""
import csv
import hashlib
import json
from contextlib import closing
from pathlib import Path

from replay import HERE, prepare
from polybot2other.twap_lead import LeadLedger

if __name__ == '__main__':
    lock = json.loads((HERE/'frozen.json').read_text())
    assert hashlib.sha256((HERE/'replay.py').read_bytes()).hexdigest() == lock['replay_sha256']
    events, _ = prepare('test')
    with closing(LeadLedger(':memory:')) as db:
        for at, market, day, remaining, model, books, mid in events:
            if remaining is None:
                db.settle(market,model,at)
                continue
            if 'p_up' in model:
                model = {**model, 'chainlink_p_up':model['p_up'], 'p_up':model['base'], 'lead_observed':True}
            db.observe(market,books,model,at)
        keys = ['slug','action','at_ms','side','qty','gross','fee','pnl']
        current = [[str(row[k]) if row[k] is not None else '' for k in keys]
                   for row in db.db.execute('SELECT * FROM trades ORDER BY at_ms,id')]
    with (HERE/'lead-base-test.csv').open() as f:
        frozen = [[row[k] for k in keys] for row in csv.DictReader(f)]
    assert current == frozen, (len(current),len(frozen),[(a,b) for a,b in zip(current,frozen) if a!=b][:2])
    print(f'{len(current)} ledger rows exactly matched frozen execution, including timestamps, fees and cents.')
