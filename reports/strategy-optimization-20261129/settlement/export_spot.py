import sqlite3, gzip, sys
from datetime import datetime, timezone
from pathlib import Path

t = lambda d: int(
    datetime.fromisoformat(d).replace(tzinfo=timezone.utc).timestamp() * 1000
)
p = Path("/opt/edgepulse/data/live-accounts/market.references.sqlite3")
d = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True)
d.execute("pragma query_only=on")
with gzip.GzipFile(fileobj=sys.stdout.buffer, mode="wb", mtime=0) as f:
    f.write(b"source_ms,received_ms,price\n")
    for a, b, px in d.execute(
        "select source_ms, received_ms,price from reference_ticks where channel='price.crypto' and source_ms>=? and source_ms<? order by source_ms",
        (t("2026-11-24") - 120000, t("2026-11-29")),
    ):
        f.write(f"{a},{b},{px}\n".encode())
