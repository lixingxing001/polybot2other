"""Partition the two original Chainlink channels by source time with a trailing lookback."""
from contextlib import ExitStack
import csv
from datetime import datetime, timezone
import gzip
from books import BOOKS


def main():
    root = BOOKS/'november'
    start = 1795564800
    stamps = range(start, start+120*3600, 3600)
    paths = [root/datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%d/%H')/'oracle.csv.gz' for t in stamps]
    with gzip.open(BOOKS/'nov-oracle.csv.gz', 'rt') as source, ExitStack() as stack:
        reader = csv.DictReader(source)
        writers = []
        for path in paths:
            handle = stack.enter_context(gzip.open(path.with_suffix('.part'), 'wt', compresslevel=2, newline=''))
            writer = csv.DictWriter(handle, fieldnames=reader.fieldnames)
            writer.writeheader()
            writers.append(writer)
        for row in reader:
            t = int(row['source_ms'])//1000
            i = (t-start)//3600
            if 0 <= i < len(writers):
                writers[i].writerow(row)
            # Warm the next hour with the observations collected immediately before it.
            if 0 <= i+1 < len(writers) and t >= start+(i+1)*3600-32*60:
                writers[i+1].writerow(row)
    for path in paths:
        path.with_suffix('.part').replace(path)


if __name__ == '__main__':
    main()
