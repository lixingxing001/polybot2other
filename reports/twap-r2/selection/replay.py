"""Observe each market's first R1 BUY_PENDING when replaying the unmodified production ledger."""
from collections import Counter,defaultdict
from datetime import datetime
import csv
import json
from pathlib import Path
from statistics import mean

from polybot2other.split_ledger import _book
from polybot2other.twap_ledger import CONFIRM_MS,INTENT_TTL_MS,SCALE,TwapLedger
from replay_twap import BEIJING,BOOKS,FLAGS,SPOT,load_events
import replay_twap

HERE=Path(__file__).resolve().parent
FIRST_ASK_BANDS=[.2,.35,.50,.65,.80]


def score(prob_up,side):
    if prob_up is None:return None
    return prob_up if side=='Up' else 1-prob_up


class AuditLedger(TwapLedger):
    instance=None
    def __init__(self,path):
        super().__init__(path)
        self.first={}
        self.fills={}
        AuditLedger.instance=self

    def observe(self,market,books,model,at):
        super().observe(market,books,model,at)
        slug=market['slug']
        row=self.db.execute('SELECT pending,decision FROM rounds WHERE slug=?',(slug,)).fetchone()
        if not row or not row['decision']:
            return
        d=json.loads(row['decision'])
        pending=json.loads(row['pending']) if row['pending'] else None
        if d['action']=='BUY':
            fill=self.db.execute("SELECT at_ms,intent_ms,side,qty,gross,fee FROM trades WHERE slug=? AND action='BUY'",(slug,)).fetchone()
            assert fill['at_ms']==at and slug not in self.fills
            self.fills[slug]=dict(fill)
        if slug not in self.first:
            if not pending or pending['action']!='BUY':
                return
            assert pending['at']==at and d['price'] is not None
            side=pending['side']; raw=books[market[side.lower()]]
            self.first[slug]=dict(slug=slug,date=datetime.fromtimestamp(at/1000,BEIJING).date().isoformat(),
                intent_ms=at,elapsed=(at-market['start']*1000)/1000,side=side,p=score(d['p_up'],side),
                cost=d['price'],limit=pending['limit']/SCALE,book_source=pending['source'],
                first_bid=max(p for p,q in raw['bids']),initial_ask=min(p for p,q in raw['asks']),
                additional_pending_frames=0,transition=None,transition_ms=None)
            return
        c=self.first[slug];side=c['side'];first=c['intent_ms']
        if first==at:return
        if c['transition'] is None:
            if pending and pending['at']==first:
                c['additional_pending_frames']+=1
            elif slug in self.fills and self.fills[slug]['intent_ms']==first:
                c['transition']='original_filled'
            elif at-first>INTENT_TTL_MS:
                c['transition']='expired_or_first_next_frame_late'
            elif pending and pending['side']!=side:
                c['transition']='replaced_opposite'
            elif pending:
                c['transition']='replaced_same_side'
            elif '原委托限价' in d['reason']:
                c['transition']='limit_or_minimum_failed'
            elif d['p_up'] is None or '盘口' in d['reason'] and '含费卖价' not in d['reason']:
                c['transition']='data_or_model_unavailable'
            else:
                c['transition']='signal_or_executable_size_lost'
            if c['transition'] is not None:
                c['transition_ms']=at
        if 'next_ask' not in c and 0<at-first<=INTENT_TTL_MS:
            parsed=[_book(books.get(market[k]),at) for k in ('up','down')]
            if not all(parsed):return
            b=parsed[0 if side=='Up' else 1]
            if b['source']>max(first,c['book_source']) and b['received']>=first+CONFIRM_MS:
                c.update(next_ask=b['asks'][0][0]/SCALE,next_bid=b['bids'][0][0]/SCALE,
                         next_ms=at,next_p=score(d['p_up'],side))


def describe(rows):
    known=[r for r in rows if r['winner'] in ('Up','Down')]
    if not known:return {'markets':len(rows),'binary_official_results':0}
    quote=[r for r in known if 'next_ask' in r]
    def avg(field):return mean(r[field] for r in known)
    p,cost,w=avg('p'),avg('cost'),avg('win')
    return {'markets':len(rows),'binary_official_results':len(known),'wins':sum(r['win'] for r in known),
            'mean_probability':p,'mean_original_cost':cost,'actual_win_rate':w,
            'actual_minus_model':w-p,'actual_minus_original_cost':w-cost,
            'mean_time_after_open_sec':avg('elapsed'),'qualifying_next_book':len(quote),
            'next_ask_at_or_below_original':sum(r['next_ask']<=r['initial_ask']+1e-10 for r in quote),
            'mean_next_ask_minus_first_ask':mean(r['next_ask']-r['initial_ask'] for r in quote) if quote else None,
            'transition_counts':dict(Counter(r['transition'] for r in rows))}


def main():
    replay_twap.TwapLedger=AuditLedger
    matched=replay_twap.replay(BOOKS,SPOT,FLAGS)
    reference=json.loads((replay_twap.ROOT/'reports/twap-r2/validation/r1-reference.json').read_text())
    for key in ('buys','early_sells','settled','realized','fees','quote_frames','model_frames','markets'):
        assert matched[key]==reference[key],key
    diag=AuditLedger.instance
    _,events=load_events(BOOKS)
    winners={slug:w for _,kind,slug,w in events if kind}
    rows=[]
    for slug,c in diag.first.items():
        fill=diag.fills.get(slug)
        matching=bool(fill and fill['intent_ms']==c['intent_ms'])
        if matching:assert fill['side']==c['side'] and c['transition']=='original_filled'
        later=bool(fill and not matching)
        group='first_filled' if matching else ('later_same_side' if later and fill['side']==c['side']
                                               else 'later_opposite_side' if later else 'never_filled')
        c.update(winner=winners.get(slug),win=c['side']==winners.get(slug),group=group,
                 eventual_fill_ms=fill['at_ms'] if fill else None,actual_intent_ms=fill['intent_ms'] if fill else None,
                 actual_buy_price=(fill['gross']+fill['fee'])/fill['qty'] if fill else None)
        if c['transition'] is None:c['transition']='no_later_frame'
        rows.append(c)
    rows.sort(key=lambda r:r['intent_ms'])
    assert len({r['slug'] for r in rows})==len(rows) and len(diag.fills)==matched['buys']
    exact=[r for r in rows if r['group']=='first_filled'];miss=[r for r in rows if r['group']!='first_filled']
    groups={'all_first_intents':rows,'first_filled':exact,'first_not_filled':miss,
            **{key:[r for r in rows if r['group']==key] for key in ['later_same_side','later_opposite_side','never_filled']}}
    strata=defaultdict(list)
    for r in rows:
        tier=sum(r['cost']>=cut for cut in FIRST_ASK_BANDS)
        phase='early' if r['elapsed']<=60 else ('late' if r['elapsed']>=240 else 'middle')
        strata[f'{phase}_{tier}'].append(r)
    # Reweight missed markets to the original fills' price/time composition. Restrict to common support.
    weighted=Counter();comparables=[]
    for key,rs in sorted(strata.items()):
        yes=describe([r for r in rs if r['group']=='first_filled'])
        no=describe([r for r in rs if r['group']!='first_filled'])
        if yes.get('binary_official_results',0)>=3 and no.get('binary_official_results',0)>=3:
            n=yes['binary_official_results']
            weighted.update(n=n,matched_gap=n*yes['actual_minus_model'],other_gap=n*no['actual_minus_model'],
                            matched_rate=n*yes['actual_win_rate'],other_rate=n*no['actual_win_rate'])
            comparables.append(key)
    norm=weighted['n']
    report={'reconciliation':{k:matched[k] for k in ('buys','early_sells','settled','realized','fees')},
            'total_markets':matched['markets'],'first_intent_markets':len(rows),'groups':{k:describe(v) for k,v in groups.items()},
            'price_time_matched':dict(filled_n=norm,strata=len(comparables),ask_bins=FIRST_ASK_BANDS,
                                     **{k:v/norm for k,v in weighted.items() if k!='n'}) if norm else {},
            'days':{d:{name:describe([r for r in subset if r['date']==d])
                       for name,subset in [('all',rows),('filled',exact),('not_filled',miss)]}
                    for d in sorted({r['date'] for r in rows})}}
    (HERE/'result.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    with (HERE/'first-intents.csv').open('w') as f:
        out=csv.DictWriter(f,fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
        out.writeheader();out.writerows(rows)
    print(json.dumps(report['groups'],ensure_ascii=False,indent=2))
    print(report['price_time_matched'])


if __name__=='__main__':main()
