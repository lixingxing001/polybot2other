"""Export immutable MAIN-R1 selector inputs from the active Paper campaign (read-only)."""

from datetime import datetime
import gzip
import json
from pathlib import Path
import sqlite3
import sys

cut = datetime.fromisoformat("2026-11-28T23:50:00+08:00").timestamp()
campaign = Path(sys.argv[1]).resolve()
db = sqlite3.connect(
    (campaign / "portfolio/paper.sqlite3").as_uri() + "?mode=ro", uri=True
)
db.execute("pragma query_only=on")
db.execute("begin")
cohorts = [
    (at, json.loads(data))
    for at, data in db.execute(
        "select available_at,payload_json from main_r1_selector_cohorts where available_at<=? order by available_at",
        (cut,),
    )
]
decisions = list(
    db.execute(
        """select round_id,started_at,decision_at,regime,candidate_key,
    json_extract(payload_json,'$.reason') from main_r1_selector_decisions where decision_at<=? order by decision_at,round_id""",
        (cut,),
    )
)
config = json.loads(
    db.execute("select config_json from main_r1_selector_meta").fetchone()[0]
)
payload = dict(
    campaign=campaign.name,
    cutoff=cut,
    config=config,
    cohorts=cohorts,
    decisions=decisions,
    paper_orders=db.execute(
        "select count(*) from paper_orders where created_at<=?", (cut,)
    ).fetchone()[0],
)
sys.stdout.buffer.write(
    gzip.compress(json.dumps(payload, separators=(",", ":")).encode(), mtime=0)
)
