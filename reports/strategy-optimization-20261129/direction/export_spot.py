"""Read-only export on the same archive host; times match the frozen L1 replay."""
import gzip
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

start = int(datetime.fromisoformat("2026-11-24T00:00:00+08:00").timestamp()) - 180
end = int(datetime.fromisoformat("2026-11-28T23:50:00+08:00").timestamp())
db = sqlite3.connect(Path("/opt/edgepulse/data/live-accounts/market.references.sqlite3").as_uri()+"?mode=ro", uri=True)
db.execute("pragma query_only=on")
with gzip.GzipFile(fileobj=sys.stdout.buffer, mode="wb", mtime=0) as output:
    for stamp, receipt, price in db.execute(
        """select source_ms,received_ms,price from reference_ticks
           where channel='price.crypto' and source_ms>=? and source_ms<? and received_ms<?
           order by source_ms""", (start*1000, end*1000, end*1000)
    ):
        output.write(f"{stamp},{receipt},{price}\n".encode())
db.close()
