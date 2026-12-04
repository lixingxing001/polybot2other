"""Write chronological settled equity for both $100 directional accounts."""
import csv
from datetime import datetime, timezone
import json
from pathlib import Path

from direction import main_input, production
from direction_delayed import main as run_delayed
from polybot2other.tail_market import SCALE

HERE = Path(__file__).resolve().parent

def write_equity(destination):
    markets, events = main_input()
    _, _, immediate, _ = production(markets, events, 0)
    delayed = []
    run_delayed(settlement_rows=delayed)
    expected = {
        'immediate': json.loads((HERE/'direction-results.json').read_text())['continuous_100']['all'],
        'next_quote': json.loads((HERE/'direction-delayed-results.json').read_text())['settled'],
    }
    rows = []
    for account, settlements in [('immediate', immediate), ('next_quote', delayed)]:
        balance = 100 * SCALE
        for row in sorted(settlements, key=lambda r: (r['settled_ms'], r['slug'])):
            balance += row['pnl']
            dt = datetime.fromtimestamp(row['settled_ms']/1000, timezone.utc)
            rows.append((dt.isoformat(timespec='milliseconds'), account, row['slug'],
                         f"{row['pnl']/SCALE:.6f}", f"{balance/SCALE:.6f}"))
        assert len(settlements) == expected[account]['settled']
        assert balance == 100*SCALE + round(expected[account]['net']*SCALE)
    with destination.open('w',newline='',encoding='utf-8') as output:
        writer = csv.writer(output)
        writer.writerow(('settled_at_utc','account','market','net_pnl_usd','settled_balance_usd'))
        writer.writerows(sorted(rows))

if __name__ == '__main__':
    write_equity(HERE/'direction-equity.csv')
