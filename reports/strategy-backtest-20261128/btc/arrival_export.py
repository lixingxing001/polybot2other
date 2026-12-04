"""Export contemporaneous public top-level books for sized Kelly intents only."""
import json
from pathlib import Path
import sqlite3
import sys
rid,at=sys.argv[1],float(sys.argv[2])
root=Path('/opt/edgepulse/main-r1/runs')
rows=[]
for p in root.glob('*/shadows/MAIN/paper.sqlite3'):
    db=sqlite3.connect(p.as_uri()+'?mode=ro',uri=True)
    db.execute('pragma query_only=on')
    for encoded, in db.execute('select detail_json from main_r1_decisions where round_id=? and observed_at between ? and ?',(rid,at,at+5)):
        frame=json.loads(encoded).get('frame') or {}
        if frame.get('error') or not frame.get('observed_at') or not at<=frame['observed_at']<=at+5: continue
        rows.append({'at':frame['observed_at'],'quotes':frame.get('quotes',{})})
    db.close()
print(json.dumps({rid:sorted(rows,key=lambda x:x['at'])},separators=(',',':')))
