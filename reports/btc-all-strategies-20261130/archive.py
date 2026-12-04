"""A single chronological receipt-time history with executable books on both sides."""
from bisect import bisect_left, bisect_right
import csv
from dataclasses import replace
import gzip
import json
import os
import time
from unittest.mock import patch

from books import BOOKS, HERE, PREVIOUS, ROOT, SOURCE
import inputs
from polybot2other.optimized_reference import SPOT
from polybot2other.strategy import multi_source_price_context

base_frame = inputs.frame


def full_frame(slug, market, at, target, ready, refs, books):
    frame = base_frame(slug, market, at, target, ready, refs, books)
    for side, book in zip(('Up', 'Down'), books):
        if side in frame.quotes:
            assert len(book) == 10 and book[9][0] == [book[0], book[1]]
            frame.quotes[side]['bids'] = [dict(price=p, size=q) for p, q in book[9]]
    frame.price.update(target_price=target, target_price_fallback=False,
                       target_price_source='shared:verified_opening')
    frame.price['multi_context'] = multi_source_price_context(frame.price, int(at*1000))
    # There is exactly one checked book pair at any grid instant for each round.
    return replace(frame, snapshot_id=f'{slug}@{at}')


class Archive(inputs.October):
    def __init__(self):
        super().__init__()
        self.paths = list(SOURCE.glob('2026-10-*/*/oracle.csv.gz'))
        spot_paths = list(self.paths)
        if os.getenv('BTC_ARCHIVE_NOVEMBER') == '1':
            nov = BOOKS/'november'
            official = json.loads((nov/'official.json').read_bytes())
            added = set()
            for slug, cond, up, down, winner, receipt in inputs.read(PREVIOUS/'nov-labels.jsonl.gz'):
                start = int(slug.rsplit('-', 1)[1])
                market = official[slug]
                assert market['condition'].lower() == cond.lower() and market['tokens'] == [up, down]
                assert market['sides'][market['outcome_prices'].index('1')] == winner and receipt >= start+300
                assert slug not in self.markets and market['config']['id'] == 'btc-5m-twap-60'
                self.markets[slug] = inputs.Contract(start,cond,up,down,market['fees']['rate'],
                    market['fees']['exponent'],market['minimum'],winner,receipt)
                added.add(slug)
            self.official.update(official)
            hours = sorted(nov.glob('2026-11-*/*/oracle.csv.gz'))
            assert len(hours) == 120 and len(added) == len(official) == 1440
            self.paths.extend(hours)
            spot_paths.append(BOOKS/'nov-oracle.csv.gz')
        self.now = min(m.start for m in self.markets.values())
        self.current = None
        first, streamed = {}, {}
        for path in spot_paths:
            with gzip.open(path, 'rt') as handle:
                for row in csv.DictReader(handle):
                    if row['channel'] != SPOT:
                        continue
                    stamp = int(row['source_ms'])
                    item = float(row['received_ms']), float(row['exact_price'])
                    for series in ((first, streamed) if row['snapshot'] == '0' else (first,)):
                        prior = series.get(stamp)
                        if prior:
                            assert abs(prior[1] - item[1]) < .000001
                        if prior is None or item[0] < prior[0]:
                            series[stamp] = item
        self.spot = inputs.History((t, r, p) for t, (r, p) in first.items())
        self.live_points = inputs.History((t, r, p) for t, (r, p) in streamed.items())

    def points(self, channel, start, end):
        self.spot.clock = self.now*1000
        return self.spot.points(channel, start, end)

    def selector_history(self, start, end):
        assert end <= self.now*1000 + .001
        s = self.live_points
        lo, hi = bisect_left(s.stamps, start), bisect_right(s.stamps, end)
        return [dict(source_ms=t, received_ms=rec, price=p) for t, rec, p in s.rows[lo:hi] if rec <= end]

    def stream(self):
        def ready_paths():
            for path in sorted(self.paths, key=lambda p:(p.parent.parent.name,p.parent.name)):
                if path.parent.parent.name.startswith('2026-11'):
                    marker=path.parent/'hashes.json'
                    if os.getenv('BTC_BOOKS_IN_PROGRESS')=='1' and not marker.is_file():
                        print('Waiting for checked books',path.parent.parent.name,path.parent.name,flush=True)
                        deadline=time.monotonic()+3600
                        while not marker.is_file() and time.monotonic()<deadline:
                            time.sleep(1)
                    assert marker.is_file() and len(json.loads(marker.read_text()))==3, marker
                yield path
        with patch.object(inputs, 'CACHE', BOOKS), patch.object(inputs, 'frame', full_frame):
            for frame in super().stream(ready_paths(), chronological=True):
                self.current = frame
                self.now = frame.observed_at
                yield frame

    def meta(self, frame):
        contract = self.markets[frame.market.round_id]
        # Token-specific tick changes can arrive at different times. Execution validates each
        # submitted token against the common market precision.
        tick = next((q['tick_size'] for q in frame.quotes.values()), '0.01')
        return dict(fee_rate=contract.rate, fee_exponent=contract.exponent, tick_size=tick)
