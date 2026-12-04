"""Mechanical checks of the frozen rules at the production ledger entry point."""
import json
from confirmation import ConfirmationLedger,load_hooks,S

M={'slug':'btc-updown-5m-1800000000','start':1800000000,'end':1800000300,
   'up':'u','down':'d','condition':'c'}


def step(ledger,second,ask,p=.7):
    at=M['start']*1000+second*1000
    def b(bid,offer):
        return dict(bids=[(round(bid,2),100)],asks=[(round(offer,2),100)],min_size=5,tick=.01,
                    source_ms=at-20,received_ms=at-10,fee_rate=.05)
    ledger.observe(M,{'u':b(ask-.01,ask),'d':b(1-ask,1.01-ask)},
                   dict(p_up=p,as_of_ms=at-20),at)
    stored=ledger.db.execute('SELECT decision,pending FROM rounds').fetchone()
    return json.loads(stored['decision']),json.loads(stored['pending']) if stored['pending'] else None


def main():
    load_hooks()
    for v in ('A','B'):
        ledger=ConfirmationLedger(':memory:',v)
        _,first=step(ledger,1,.55)
        assert step(ledger,3,.54)[0]['action']=='WAIT'
        _,replacement=step(ledger,5,.54)
        assert replacement['at']>first['at']
        assert step(ledger,7,.54)[0]['action']=='BUY'
        fill=ledger.db.execute('SELECT * FROM trades').fetchone()
        assert fill['intent_ms']==replacement['at']
        ledger.close()
        ledger=ConfirmationLedger(':memory:',v)
        _,first=step(ledger,1,.55)
        d,_=step(ledger,3,.56)
        assert d['action']==('BUY' if v=='B' else 'WAIT')
        if v=='B':
            fill=ledger.db.execute('SELECT * FROM trades').fetchone()
            assert fill['gross']+fill['fee']<=first['locked_budget']<=10*S
            assert fill['qty']<=first['qty'] and fill['intent_ms']==first['at']
        ledger.close()
    l=ConfirmationLedger(':memory:','B')
    _,p=step(l,1,.55,.594)
    assert p['limit']==p['first_ask']
    assert step(l,3,.56,.7)[0]['action']=='WAIT'
    l.close()
    print('Checked lower ask rejection, fresh reissue, upward tick, dual edge and locked dollars.')


if __name__=='__main__':main()
