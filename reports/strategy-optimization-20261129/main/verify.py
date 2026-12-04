"""Reconcile all four simulated order feeds and summarize a continuous $100 account."""
from collections import Counter
import gzip
import json
from study import HERE, OLD_END, digest, receipt, replay, write


def main():
    data = json.load(gzip.open(HERE / 'input.gz'))
    frozen = json.loads((HERE / 'frozen.json').read_text())
    assert frozen['sha256'] == digest()
    sums = {}
    for key, orders in data['arms'].items():
        tally = Counter()
        for order in orders:
            shares, _, _, evidence = receipt(order, False)
            tally[order['phase']] += 1
            tally[evidence] += 1
            if shares:
                tally['levels_verified'] += len(order['fills'])
        sums[key] = dict(tally)
    cohorts = [r for r in data['cohorts'] if r['coverage_complete'] and r['available'] < OLD_END]
    common = {}
    for key in data['arms']:
        settled = [r['arms'][key] for r in cohorts if r['arms'][key]['status'] == 'SETTLED']
        common[key] = dict(fills=len(settled), pnl=round(sum(row['pnl'] for row in settled), 6))
    # Include all original decisions, including markets with an incomplete common cohort.
    whole = {}
    for stress in (False, True):
        for arm in [None, 'FAST', 'PLUS', 'ORIGINAL']:
            result, _ = replay(data, (0, data['cut']), frozen['minimum'], arm, stress)
            whole[(arm or 'combo') + ('_stress' if stress else '_base')] = result
    incremental = {}
    holdout = json.loads((HERE / 'holdout-fills.json').read_text())
    for k in ['combo_base','combo_stress']:
        outcomes = [r['net'] for r in holdout[k] if r['net'] is not None]
        incremental[k] = dict(wins=sum(x>0 for x in outcomes), losses=sum(x<0 for x in outcomes),
            largest=round(max(outcomes, default=0.),6), without_best=round(sum(outcomes)-max(outcomes, default=0.),6))
    fa = {r['slug']:r for r in holdout['FAST_base']}
    pl = {r['slug']:r for r in holdout['PLUS_base']}
    overlap = sorted(fa.keys() & pl.keys())
    write('verification.json', dict(locked=digest(), requests=sums, through_old_cutoff_common=len(cohorts),
        common_results=common, all_decisions_continuous=whole, holdout_sensitivity=incremental,
        holdout_fixed_comparison=dict(fast=len(fa),plus=len(pl),unique=len(fa.keys()|pl.keys()),
            shared=len(overlap),same_side=sum(fa[k]['side']==pl[k]['side'] for k in overlap))))
    print(json.dumps(whole['combo_base'],indent=2))
    print(json.dumps(whole['combo_stress'],indent=2))


if __name__ == '__main__':
    main()
