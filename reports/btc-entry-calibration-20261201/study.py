"""Test a frozen score correction against the original BTC Paper execution."""
import argparse
import csv
import gzip
import json
import math
import sys
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[1]
ORIGINAL = HERE.parent / 'btc-all-strategies-20261130'
FRESH = PROJECT / 'data/backtest-cache/btc-entry-calibration-20261201'
sys.path.insert(0, str(ORIGINAL))
import archive
import inputs
from formal import AccountReplay, NAMES
from polybot2other.main_r1_execution import _fee_safe_ceiling
from polybot2other.optimized_fast import FastDecisionJournal
from polybot2other.optimized_reference import SPOT

KEYS = ('MAIN', 'MAIN_OPTIMIZED', 'MAIN_OPTIMIZED_FAST')
EDGE = .02
TRAIN_END = int(datetime(2026,11,1,tzinfo=timezone.utc).timestamp())
FRESH_START = int(datetime(2026,11,30,tzinfo=timezone.utc).timestamp())
FRESH_HOURS = 12


def freeze():
    corrections = {}
    for key in KEYS:
        with gzip.open(ORIGINAL / (key+'.json.gz'), 'rt') as file:
            trades = json.load(file)['trades']
        by_market = defaultdict(list)
        for trade in trades:
            if trade['settled_at'] < TRAIN_END:
                hit = float(trade['winner'] == trade['side'])
                by_market[trade['round_id']].append(trade['confidence'] - hit)
        bias = mean(mean(residuals) for residuals in by_market.values())
        corrections[key] = dict(markets=len(by_market), entries=sum(map(len,by_market.values())),
                                score_overstatement=max(0.,bias))
    protocol = dict(training_results_known_before_utc='2026-11-01',
        previous_archive_check='2026-11-25/2026-11-29 UTC, each account starts flat',
        new_market_check='2026-11-30 00:00 through 12:00 UTC, 144 consecutive markets, each account starts flat',
        opening_budget=20, starting_cash=1000, min_after_fee_edge=EDGE,
        correction='subtract the mean historical score minus hit, one vote per market; never increase a score',
        execution='original independent funded Paper engine, half displayed liquidity, native risk stops, official resolution',
        delay_seconds=1, new_market_delay_stress_seconds=3, corrections=corrections)
    path = HERE/'protocol.json'
    if path.exists():
        assert json.loads(path.read_bytes()) == protocol
    else:
        path.write_text(json.dumps(protocol, ensure_ascii=False, indent=2)+'\n')
    return protocol


class Section(archive.Archive):
    def __init__(self, section):
        fresh = section == 'new'
        self.book_root = FRESH if fresh else archive.BOOKS
        by_hour = self.book_root/'november'
        label_dir = FRESH if fresh else archive.PREVIOUS
        self.official = json.loads((by_hour/'official.json').read_bytes())
        self.markets = {}
        for slug, cond, up, down, winner, receipt in inputs.read(label_dir/'nov-labels.jsonl.gz'):
            record = self.official[slug]
            start = int(slug.rsplit('-',1)[1])
            assert start+300 <= receipt and record['condition'].lower() == cond.lower()
            assert record['tokens'] == [up,down] and record['sides'] == ['Up','Down']
            assert record['sides'][record['outcome_prices'].index('1')] == winner
            assert record['config']['id'] == 'btc-5m-twap-60'
            self.markets[slug] = inputs.Contract(start,cond,up,down,record['fees']['rate'],
                record['fees']['exponent'],record['minimum'],winner,receipt)
        self.paths = sorted(by_hour.glob('2026-11-*/*/oracle.csv.gz'))
        n = FRESH_HOURS if fresh else 120
        assert len(self.paths) == n and len(self.markets) == len(self.official) == n*12
        self.now = min(x.start for x in self.markets.values())
        self.current = None
        self.checks = []
        spot = {}
        with gzip.open(self.book_root/'nov-oracle.csv.gz', 'rt') as f:
            for row in csv.DictReader(f):
                if row['channel'] != SPOT:
                    continue
                t = int(row['source_ms'])
                point = float(row['received_ms']), float(row['exact_price'])
                if t in spot:
                    assert abs(spot[t][1]-point[1]) < 1e-6
                if t not in spot or point[0] < spot[t][0]:
                    spot[t] = point
        self.spot = inputs.History((t, r, px) for t,(r,px) in spot.items())

    def stream(self):
        with patch.object(archive,'BOOKS',self.book_root):
            yield from super().stream()


def apply_correction(signals, bias):
    evaluate = signals.evaluate
    def corrected(strategy, rule, market, reference, quotes, now, info, *, market_input=None):
        signal, ceiling = evaluate(strategy,rule,market,reference,quotes,now,info,market_input=market_input)
        if ceiling is None or signal.side not in ('Up','Down'):
            return signal, ceiling
        probability = max(0.,signal.confidence-bias)
        limit = _fee_safe_ceiling(probability,EDGE,ceiling,info)
        if limit is None or quotes[signal.side]['best_ask'] > limit+1e-9:
            return replace(signal,side='NO_TRADE',confidence=probability,reason='校准胜率与含费买价相差不足两个百分点'),None
        return replace(signal,confidence=probability),limit
    signals.evaluate = corrected


def run(section, key, version, delay):
    protocol = json.loads((HERE/'protocol.json').read_bytes())
    assert key in protocol['corrections'] and (delay==1 or (section=='new' and delay==3))
    source = Section(section)
    bias = protocol['corrections'][key]['score_overstatement']
    with patch.object(FastDecisionJournal,'record',lambda *args,**kwargs:None):
        wallet = AccountReplay(source,key,20,NAMES[key][1],delay,initial_balance=1000.)
        if version == 'corrected':
            apply_correction(wallet.engine.signals,bias)
        result = wallet.run()
    assert result['frames']==len(source.markets)*300 and result['observed_markets']==len(source.markets)
    for trade in result['trades']:
        price = trade['stake']/trade['shares']
        assert trade['fee'] >= 0 and trade['requested_cash']==20 and trade['stake'] <= 20
        if version == 'corrected':
            assert price+EDGE <= trade['confidence']+1.e-6
    assert math.isclose(math.fsum(t['pnl'] for t in result['trades']),result['cash']-1000,abs_tol=1.e-5)
    name = f'{section}-{key}-{version}-{delay}s.json.gz'
    with gzip.open(HERE/name,'wt') as f:
        json.dump(result,f,ensure_ascii=False,separators=(',',':'))
    print(name,len(result['trades']),round(result['cash']-1000,2),flush=True)


if __name__=='__main__':
    cli=argparse.ArgumentParser()
    sub=cli.add_subparsers(dest='action',required=True)
    sub.add_parser('freeze')
    test=sub.add_parser('run')
    test.add_argument('section',choices=('previous','new'))
    test.add_argument('key',choices=KEYS)
    test.add_argument('version',choices=('original','corrected'))
    test.add_argument('delay',type=int,choices=(1,3))
    a=cli.parse_args()
    if a.action=='freeze':
        print(json.dumps(freeze()['corrections'],indent=2))
    else:
        run(a.section,a.key,a.version,a.delay)
