"""Verify frozen TAIL fills after matching, using OutcomeTick and archived resolution records."""
from collections import defaultdict
from decimal import Decimal
import gzip
import hashlib
from importlib.metadata import version
import json
from pathlib import Path

from outcometick import Order, Strategy
from outcometick.backtest import Dataset, run


HERE = Path(__file__).resolve().parent
BASE = HERE.parents[1] / 'strategy-backtest-20261128/events/tail-input.json.gz'
D = Decimal
RATE = D('0.10')
PER_TRADE_TOLERANCE = D('0.00000501')  # Half of one unit at the published five-decimal ledger precision, plus float tolerance.
SUMMARY_TOLERANCE = D('0.00000501')


class ConfirmedPurchase(Strategy):
    def on_market_open(self, context, market):
        self.slug = market.market_id
        self.issued = False

    def on_book(self, context, event):
        if self.issued:
            return None
        self.issued = True
        price, quantity = self.p['confirmed'][self.slug]
        return Order(side='DOWN', size=quantity, limit=price, tif='fok')


def official_rows(paths):
    rows = {}
    for path in paths:
        with gzip.open(path, 'rt') as handle:
            source = json.load(handle, parse_float=D)
        for row in source['quotes']:
            if row['family'] != 'daily' or row.get('pay') not in (0, 1):
                continue
            if row['slug'] in rows:
                old = rows[row['slug']]
                assert all(old[k] == row[k] for k in ('token', 'pay', 'closed', 'cut', 'date'))
            rows[row['slug']] = row
    return rows


def decimal(value):
    return D(str(value))


def rounded_equal(value, rounded):
    assert abs(value - rounded) <= SUMMARY_TOLERANCE, (value, rounded)


def verify(record_set, official):
    records = record_set['records']
    assert len(records) == record_set['orders']
    assert len({r['slug'] for r in records}) == len(records)
    orders, markets, fixtures, filled = {}, [], [], {}
    worst_events = defaultdict(lambda: [D(0), D(0)])
    credited_events = []
    bounds = [D(0), D(0)]
    for row in records:
        slug = row['slug']
        src = official[slug]
        assert src['closed'] == row['closed'] and src['pay'] == row['payout']
        assert src['date'] == row['date'] and src['cut'] + 60 == row['entered'] < row['closed']
        limit, qty, requested, payout = map(decimal, (row['limit'], row['matched'], row['requested'], row['payout']))
        assert 0 < limit < 1 and 0 <= qty <= requested and all(x == int(x) for x in (qty, requested))
        fee = RATE * limit * (1 - limit)
        unit_cost = limit + fee
        max_cost = unit_cost * requested
        assert max_cost <= 5
        # Quantities unobserved by the print-based strategy can be zero or the remainder.
        matched_pnl = (payout - unit_cost) * qty
        full_pnl = (payout - unit_cost) * requested
        lower, upper = sorted((matched_pnl, full_pnl))
        rounded_equal(lower, decimal(row['lower']))
        rounded_equal(upper, decimal(row['upper']))
        bounds[0] += lower
        bounds[1] += upper
        worst_events[src['cut'] + 60][1] -= max_cost
        worst_events[src['closed']][0] += max_cost + lower
        credited_events.append((src['closed'], matched_pnl))
        if not qty:
            assert row['net'] == row['cost'] == row['fee'] == 0
            continue
        assert row['prints'] > 0
        filled[slug] = row
        official_token = src['token']
        # The Yes token is unused. SDK requires two binary routing IDs.
        markets.append(dict(market_id=slug, token_ids=[slug + '-unused-yes', official_token],
            labels=['Yes', 'No'], start_ts_ms=(row['entered']-1)*1000,
            trading_end_ts_ms=(row['closed']-1)*1000,
            fee={'model': 'polymarket-taker-v1', 'rate': float(RATE)},
            resolution={'outcome': 'DOWN' if payout else 'UP', 'resolved_ts_ms': src['closed']*1000}))
        # This is an accounting fixture at the frozen price/quantity, not a historical order book.
        fixtures.append(dict(event_type='book', market=slug, asset_id=official_token,
            timestamp=str(row['entered'] * 1000), bids=[], asks=[[str(limit), str(qty)]]))
        orders[slug] = (float(limit), int(qty))
    trades = []
    if filled:
        batch = run(ConfirmedPurchase, Dataset.from_frames(markets, fixtures),
                    params={'confirmed': orders}, datasets=['book'], workers=1, fok=True)
        trades = list(batch.trades)
    assert len(trades) == len(filled) == record_set['fills']
    assert {t['market_id'] for t in trades} == set(filled)
    assert sum(t['exit_px'] == 1 for t in trades) == record_set['winning_fills']
    max_errors = dict.fromkeys(('price', 'quantity', 'payout', 'fee', 'cost', 'pnl'), D(0))
    sdk_fees = sdk_pnl = sdk_payout = D(0)
    for trade in trades:
        row = filled[trade['market_id']]
        assert trade['side'] == 'DOWN' and trade['how'] == 'settled'
        assert trade['closed_ms'] == row['closed']*1000
        price, qty, payout, fee, pnl = map(decimal,
            (trade['entry_px'], trade['size'], trade['exit_px'], trade['fees'], trade['pnl']))
        errors = dict(price=abs(price-row['limit']), quantity=abs(qty-row['matched']),
            payout=abs(payout-row['payout']), fee=abs(fee-row['fee']),
            cost=abs(price*qty+fee-row['cost']), pnl=abs(pnl-row['net']))
        assert errors['price'] <= D('1e-12') and errors['quantity'] == errors['payout'] == 0
        assert max(errors.values()) <= PER_TRADE_TOLERANCE, (row['slug'], errors, trade)
        for key, value in errors.items():
            max_errors[key] = max(max_errors[key], value)
        sdk_fees += fee
        sdk_pnl += pnl
        sdk_payout += payout*qty
    cash = minimum = equity = peak = D(100)
    drawdown = D(0)
    for _, (released, reserved) in sorted(worst_events.items()):
        cash += released + reserved
        minimum = min(minimum, cash)
    for _, net in sorted(credited_events):
        equity += net
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    if 'ending_cash' in record_set:
        rounded_equal(100+sdk_pnl, decimal(record_set['ending_cash']))
    if 'without_best' in record_set:
        winner = max(trades, key=lambda t: decimal(t['pnl']))
        assert filled[winner['market_id']]['date'] == record_set['best_date']
        rounded_equal(sdk_pnl-decimal(winner['pnl']), decimal(record_set['without_best']))
    for actual, field in [(minimum,'worst_path_min_cash'), (drawdown,'realized_drawdown'),
                          (equity-100,'net'), (bounds[0],'lower'), (bounds[1],'upper')]:
        rounded_equal(actual, decimal(record_set[field]))
    rounded_equal(sum((r['fee'] for r in filled.values()), D(0)), decimal(record_set['fees']))
    assert minimum >= 0 and abs(sdk_pnl-(equity-100)) <= PER_TRADE_TOLERANCE*len(filled)
    return dict(orders=len(records), conditional_fills=len(trades), winning_fills=sum(t['exit_px']==1 for t in trades),
        sdk_fees=format(sdk_fees, '.10f'), sdk_payout=str(sdk_payout), sdk_net=format(sdk_pnl, '.10f'), ledger_net=str(record_set['net']),
        sdk_minus_ledger_net=str(sdk_pnl-decimal(record_set['net'])),
        sdk_end_cash=format(100+sdk_pnl, '.10f'), exact_lower_net=str(bounds[0]), exact_upper_net=str(bounds[1]),
        exact_lower_path_min_cash=str(minimum), exact_realized_drawdown=str(drawdown),
        largest_absolute_errors={k:str(v) for k,v in max_errors.items()})


def main():
    slices = {'train': [BASE], 'test': [BASE], 'spring': [HERE/'tail-extended.json.gz'],
              'all': [BASE, HERE/'tail-extended.json.gz'],
              'winter': [HERE/'winter-input.json.gz'], 'winter-fine': [HERE/'winter-fine-input.json.gz']}
    report = dict(sdk='OutcomeTick', version=version('outcometick'), assumed_fee_rate='0.10',
        role='Post-fill audit only. The TAIL patient-order model supplies matched shares from strictly lower same-token sell prints. Full historical queues and entry books are not available. The SDK receives synthetic accounting fixtures, not executable historical depth, and charges its taker fee formula as a conservative cost scenario for a passive order. Fixture timestamps are entry markers, not matched-at timestamps. Official No payout and resolution time come from the historical quote archive.',
        cash='Separate $100 wallet per scenario. Independent Decimal reconciliation reserves the full requested size through official settlement, computes the worst-case cash floor and both fill-uncertainty bounds. P&L is realized at official settlement. Dataset slices overlap; scenario profits must not be summed.',
        max_rounding_error_usd_per_fill=str(PER_TRADE_TOLERANCE), stages={})
    for stage, sources in slices.items():
        path = HERE/(stage+'.json')
        if not path.exists():
            assert stage == 'winter-fine'
            report['stages'][stage] = {'status': 'awaiting frozen input'}
            continue
        data = json.loads(path.read_text(), parse_float=D)
        source = official_rows(sources)
        cases = {}
        for hours, scenarios in data['trials'].items():
            for scenario, group in zip(('100pct','25pct'), scenarios, strict=True):
                cases[f'{hours}h_{scenario}'] = verify(group, source)
        report['stages'][stage] = dict(ledger_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            official_quote_files={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}, cases=cases)
        print(stage, [(name,result['conditional_fills'],result['sdk_net']) for name,result in cases.items()])
    path = HERE/'validation.json'
    validation = json.loads(path.read_text(), parse_float=D)
    assert set(validation) == {'winter', 'winter-fine'}
    assert json.loads((HERE/'train.json').read_text())['choice'] == 8
    continuous = {}
    for winter, scenarios in validation.items():
        sources = [*slices[winter], *slices['spring'], *slices['test']]
        inputs = []
        official = {}
        for part in (winter, 'spring', 'test'):
            inputs.append(json.loads((HERE/(part+'.json')).read_text(), parse_float=D)['trials']['8'])
            for slug, market in official_rows(slices[part]).items():
                if slug in official:
                    assert all(official[slug][k] == market[k] for k in ('pay','closed','token','date','cut'))
                official[slug] = market
        cases = {}
        for ix, key in enumerate(('base','stress')):
            group = scenarios[key]
            actual = group['records']
            originals = sorted((r for sim in inputs for r in sim[ix]['records']), key=lambda r: r['entered'])
            assert actual == originals
            assert len({r['date'] for r in actual}) == len(actual)
            assert all(not '2026-06' <= r['date'] < '2026-10' for r in actual)
            cases[key] = verify(group, official)
            cases[key]['date_with_largest_profit'] = group['best_date']
            cases[key]['net_without_best_verified'] = str(group['without_best'])
        continuous[winter] = dict(official_quote_files={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in sources},cases=cases)
        print('validation/'+winter, [(k,r['conditional_fills'],r['sdk_net']) for k,r in cases.items()])
    report['nondevelopment_continuous_8h'] = dict(ledger_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),scenarios=continuous)
    (HERE/'framework-check.json').write_text(json.dumps(report, indent=2)+'\n')


if __name__ == '__main__':
    main()
