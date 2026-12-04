"""Run only the two preregistered changes at the production intent and confirmation hooks."""
import argparse
from collections import Counter
from importlib.util import module_from_spec,spec_from_file_location
import inspect
import json
from pathlib import Path
from textwrap import dedent

from polybot2other import twap_ledger as live
from polybot2other.copy_market import fee_for
from polybot2other.tail_market import cost
import replay_twap

HERE=Path(__file__).resolve().parent
S=live.SCALE


class ConfirmationLedger(live.TwapLedger):
    def __init__(self,path,variant):
        super().__init__(path)
        self.variant=variant
        self.gates=Counter()

    def lock_intent(self,pending,plan,book):
        if plan.action!='BUY':return
        ask=book['asks'][0][0]
        pending.update(first_ask=ask,locked_fair=plan.fair,locked_budget=plan.net)
        if self.variant=='B':
            plus=ask+book['tick']
            qty=pending['qty']
            higher_allowed=(plus<S and
                (cost(plus,qty)+fee_for(qty,plus,book['fee']))*S <= (plan.fair-self.entry_edge)*qty)
            pending['limit']=plus if higher_allowed else ask
        self.gates['buy_intents']+=1

    def confirm_plan(self,book,plan,buy,cash,pending):
        if not buy:
            return live.sweep(book,plan.side,plan.fair,False,cash,pending['qty'],pending['limit'],entry_edge=self.entry_edge)
        ask=book['asks'][0][0]
        if ask<pending['first_ask']:
            self.gates['declining_ask']+=1
            return None
        if (self.variant=='A' and ask!=pending['first_ask']) or ask>pending['limit']:
            self.gates['ask_too_high']+=1
            return None
        fair=plan.fair if self.variant=='A' else min(plan.fair,pending['locked_fair'])
        fill=live.sweep(book,plan.side,fair,True,min(cash,pending['locked_budget']),
                        pending['qty'],pending['limit'],entry_edge=self.entry_edge)
        if not fill:
            self.gates['budget_depth_or_edge']+=1
            return None
        assert fill.net<=min(cash,pending['locked_budget']) and fill.qty<=pending['qty']
        assert all(p<=pending['limit'] for p,q,g,f in fill.legs)
        if self.variant=='B':
            assert all((g+f)*S<=(fair-self.entry_edge)*q for p,q,g,f in fill.legs)
        if ask>pending['first_ask']:self.gates['filled_after_higher_ask']+=1
        return fill


def load_hooks():
    # Preserve the entire production state machine; the only edits occur when a
    # new intent is created and when the independent-arrival sweep is called.
    source=dedent(inspect.getsource(live.TwapLedger.observe))
    origin='source=book["source"], limit=plan.legs[-1][0], qty=plan.qty)'
    confirm='confirmed = sweep(book, plan.side, plan.fair, buy, budget,'
    assert source.count(origin)==1 and source.count(confirm)==1
    lines=source.splitlines()
    start=next(i for i,line in enumerate(lines) if confirm in line)
    assert 'pending["qty"], pending["limit"], entry_edge=self.entry_edge)' in lines[start+1]
    indent=lines[start][:len(lines[start])-len(lines[start].lstrip())]
    lines[start:start+2]=[indent+'confirmed = self.confirm_plan(book, plan, buy, budget, pending)']
    hook=next(i for i,line in enumerate(lines) if origin in line)
    indent=lines[hook-1][:len(lines[hook-1])-len(lines[hook-1].lstrip())]
    lines.insert(hook+1,indent+'self.lock_intent(pending,plan,book)')
    namespace={}
    exec(compile('\n'.join(lines),'in_memory_r1_confirmation_experiment','exec'),live.__dict__,namespace)
    ConfirmationLedger.observe=namespace['observe']


class Parallel:
    summary={}
    def __init__(self,path):
        self.base=live.TwapLedger(path)
        self.alts={v:ConfirmationLedger(path,v) for v in ('A','B')}
        self.db=self.base.db
        self.at=0
        self.settlements=[]

    def observe(self,m,b,model,at):
        self.at=at
        self.base.observe(m,b,model,at)
        for d in self.alts.values():d.observe(m,b,model,at)

    def settle(self,m,w,at):
        self.at=at
        self.settlements.append((at,1,m['slug'],w))
        self.base.settle(m,w,at)
        for d in self.alts.values():d.settle(m,w,at)

    def snapshot(self,at):
        return self.base.snapshot(at)

    def close(self):
        for variant,ledger in [('original',self.base),*self.alts.items()]:
            acct=ledger.snapshot(self.at)['account']
            dd=peak=pnl=0
            for r in ledger.db.execute('SELECT pnl FROM trades ORDER BY at_ms,id'):
                pnl+=r[0] or 0;peak=max(peak,pnl);dd=max(dd,peak-pnl)
            assert abs(acct['cash']+acct['basis']-1000-pnl/S)<1e-6
            holds,days=replay_twap.entry_comparison(ledger,self.settlements)
            self.summary[variant]={'account':acct,'drawdown':dd/S,'gates':dict(getattr(ledger,'gates',{})),
                                   'same_entries_hold':holds,'by_beijing_entry_date':days}
            ledger.close()


def main():
    cmd=argparse.ArgumentParser()
    cmd.add_argument('window',choices=['november','october18'])
    args=cmd.parse_args()
    load_hooks()
    if args.window=='november':
        replay_twap.TwapLedger=Parallel
        original=replay_twap.replay(replay_twap.BOOKS,replay_twap.SPOT,replay_twap.FLAGS)
        ref=json.loads((replay_twap.ROOT/'reports/twap-r2/validation/r1-reference.json').read_text())
        for key in ['buys','early_sells','settled','realized','fees','max_realized_drawdown','quote_frames']:
            assert original[key]==ref[key],key
    else:
        root=replay_twap.ROOT/'reports/strategy-optimization-20261129/direction/twap-october'
        spec=spec_from_file_location('r1_external_oct',root/'replay.py')
        october=module_from_spec(spec);spec.loader.exec_module(october)
        october.TwapLedger=Parallel
        original=october.replay()
        ref=json.loads((root/'result.json').read_text())
        for key in ['account','counts','max_realized_drawdown','comparison','input_sha256']:assert original[key]==ref[key],key
    result={'window':args.window,'baseline_reconciled':True,'variants':Parallel.summary}
    (HERE/f'confirmation-{args.window}.json').write_text(json.dumps(result,indent=2)+'\n')
    print([(v,r['account']['entries'],r['account']['realized'],r['drawdown']) for v,r in Parallel.summary.items()])


if __name__=='__main__':main()
