from contextlib import closing

from polybot2other.twap_lead import ClosedSeconds, LeadLedger

START = 1_790_000_100
MARKET = dict(slug=f"btc-updown-5m-{START}", start=START, end=START+300,
              condition="btc", up="u", down="d")


def test_second_close_must_be_final_before_request_and_arrived_before_signal():
    cache = ClosedSeconds()
    def bar(second, close):
        return [second*1000, 0, 0, 0, close, 0, (second+1)*1000-1]
    model=dict(p_up=.5,p_down=.5,spot=100.,as_of_ms=5000,projected_final_twap=100.,
               target_price=100.,remaining_sigma_dollars=1.,tau_minutes=.5)
    cache.record([bar(4,100),bar(5,101),bar(6,110)],6100,6600)
    assert 6 not in cache.bars
    assert not cache.correct(model,6550)["lead_observed"]
    seen=cache.correct(model,6700)
    assert seen["lead_observed"] and seen["lead_received_ms"]==6600
    assert .69 < seen["p_up"] < .70 and abs(seen["lead_delta_dollars"]-.5)<1e-6
    assert not cache.correct(model,7600)["lead_observed"]


def test_l1_window_uplift_postsignal_depth_and_independent_threshold():
    with closing(LeadLedger(":memory:")) as ledger:
        def tick(age,p=.70,base=.68,size=50,stale=False):
            t=START*1000+age
            def book(bid,ask,vol):
                return dict(bids=[(bid,vol)],asks=[(ask,vol),(ask+.01,50)],min_size=5,
                            source_ms=t,received_ms=t,fee_rate=.05,tick=.01)
            books={"u":book(.51,.54,size),"d":book(.45,.48,50)}
            model=dict(p_up=p,chainlink_p_up=base,as_of_ms=t,lead_observed=not stale)
            ledger.observe(MARKET,books,model,t)
            return ledger.snapshot(t)
        assert not tick(120000)["trades"]
        assert tick(180000,p=.60,base=.57)["decisions"][0]["action"]=="WAIT"  # fees take net edge below 6pp
        assert tick(181000,stale=True)["decisions"][0]["action"]=="WAIT"
        assert tick(182000,size=4)["decisions"][0]["action"]=="WAIT"
        assert tick(183000,base=.699)["decisions"][0]["action"]=="WAIT"
        assert tick(184000)["decisions"][0]["action"]=="BUY_PENDING"
        report=tick(185100,base=.7)  # original impulse already reflected by Chainlink
        assert report["rules"]["entry_edge"]==.06
        assert report["account"]["entries"]==1 and report["trades"][0]["side"]=="Up"
        assert tick(187000,.25,.25)["decisions"][0]["action"]=="SELL_PENDING"
        assert tick(188100,.25,.25)["account"]["early_exits"]==1
