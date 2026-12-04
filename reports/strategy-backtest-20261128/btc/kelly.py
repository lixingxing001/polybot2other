"""Replay each original Kelly decision and release official labels strictly at receipt."""
from collections import Counter
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import tempfile
from polybot2other.kelly_model import KellyModel
from export import END

HERE=Path(__file__).resolve().parent
CUT=int(datetime.fromisoformat('2026-11-27T12:00:00+08:00').timestamp())
MICRO=1000000
def time_label(stamp):
    return datetime.fromtimestamp(stamp,timezone.utc).isoformat()
def summarize(rows):
    pnl=fees=equity=peak=drawdown=spent=0
    wins=0
    for r in sorted(rows,key=lambda r:r['settled']):
        fees+=r['fees']
        spent+=r['cost']
        delta=r['payout']-r['cost']
        equity+=delta
        wins+=int(delta>0)
        peak=max(peak,equity)
        drawdown=max(drawdown,peak-equity)
    return dict(settled=len(rows),wins=wins,cost=spent/MICRO,fees=fees/MICRO,net=equity/MICRO,
                settlement_drawdown=drawdown/MICRO)

def main():
    events,observers,candidates=[],[],[]
    for kind,r in map(json.loads,gzip.open(HERE/'kelly.jsonl.gz','rt')):
        if kind=='k':
            candidates.append(r)
            events.append((r['recorded_at'],'signal',r))
            if r['label_observed_at'] and r['label_observed_at']<END:
                events.append((r['label_observed_at'],'label',r))
        else: observers.append(r)
    gates=Counter()
    train=[]
    validation=[]
    with tempfile.TemporaryDirectory() as folder:
        now=min(e[0] for e in events)-1
        model=KellyModel(Path(folder).resolve()/'replay.sqlite3',clock=lambda:now)
        for now,kind,r in sorted(events,key=lambda e:e[0]):
            if kind=='label':
                model.resolve(r['round_id'],r['outcome'],now,r['label_source'])
                continue
            v=model.observe(r['round_id'],r['side'],r['raw_score'],r['time_left'],r['decision_at'],r['ends_at'],r['quote_cost'],r['signal_family'])['prediction']
            saved=json.loads(r['prediction_json'])
            # Archived old candidates may have been imported as a different
            # campaign, but these original detector-time forecasts must agree.
            if v!=saved:
                raise ValueError((r['round_id'],[k for k in v if v[k]!=saved.get(k)]))
            assert v['training']['latest_label_at'] is None or v['training']['latest_label_at']<r['decision_at']
            train.append(v['training']['markets'])
            validation.append(v['validation']['markets'])
            gates['ready' if v['ready'] else 'training' if not v['training']['sufficient'] else 'validation']+=1
        model.close()
    out={'strategy':'KELLY-R1 production probability gate across fixed, 0.1-Kelly and 0.25-Kelly',
         'first_utc':time_label(candidates[0]['decision_at']),'last_utc':time_label(candidates[-1]['decision_at']),
         'through_utc':time_label(END),'holdout_utc':time_label(CUT),
         'original_forecasts_exactly_reproduced':len(candidates),'official_labels':sum(k=='label' for _,k,_ in events),
         'gate_counts':gates,'holdout_signals':sum(r['decision_at']>=CUT for r in candidates),
         'largest_at_decision_training_bucket':max(train),'maximum_at_decision_validation_labels':max(validation)}
    assert not gates['ready'], 'Forecasts became eligible. Run execution before reporting trade metrics.'
    out['arms']={a:{'orders':0,'net':0,'fees':0,'settlement_drawdown':0} for a in ['fixed','0.1 Kelly','0.25 Kelly']}
    out['raw_observer_ledger_only']={}
    for name,subset in [('all',observers),('before_holdout',[r for r in observers if r['decision_at']<CUT]),
                        ('holdout',[r for r in observers if r['decision_at']>=CUT])]:
        fills=[r for r in subset if r['quantity'] and r['settled'] and r['settled']<END]
        out['raw_observer_ledger_only'][name]={**summarize(fills),'signals':len(subset)}
    return out
if __name__=='__main__':
    print(json.dumps(main(),indent=2))
