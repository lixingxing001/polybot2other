from dataclasses import replace
from unittest.mock import patch

import pytest

from polybot2other import kelly_pullback_shadow as shadow
from polybot2other.kelly_model import OFFICIAL_SOURCE
from polybot2other.models import MarketRound
from polybot2other.paper_execution import ExecutionPolicy
from polybot2other.shared_market_inputs import MarketInputs

START = 1_800_000_000.
INFO = {"tick_size":"0.01","fee_rate":.05,"fee_exponent":1.}


def create(tmp, at=START):
    return shadow.PullbackShadow(tmp/"experiment.sqlite3", started_at=at, min_edge=.02, policy=ExecutionPolicy())


def frame(at, rid, *, side="Down", size=90, market=None):
    market = market or MarketRound(rid,"BTC",at-30,at+270,100,condition_id="condition"+rid,up_token="up",down_token="down")
    book = {"token_id":side.lower(),"condition_id":market.condition_id, "source_ms":at*1000, "received_ms":at*1000,
            "min_order_size":1, "tick_size":"0.01", "best_ask":.43, "best_bid":.41,
            "asks":[{"price":.43,"size":size}],"bids":[{"price":.41,"size":10}]}
    return MarketInputs(market,{}, {},{side:book},at,str(at),None)


def opportunity(f,side="Down"):
    return dict(round_id=f.market.round_id,side=side,decision_at=f.observed_at,origin_decision_at=f.observed_at-15,
                snapshot_id=f.snapshot_id,entry_policy=shadow.ENTRY_POLICY,paper_limit=10.,visible_budget=15.,
                quote_cost=.442,ceiling=.53,probability={"p_est":.61,"p_conservative":.57},signal={"move_bps":6})


def force_ready(lower=.60):
    return patch.object(shadow, "estimate", return_value=dict(ready=True,p_est=.64,p_conservative=lower,reason="test"))


def test_paired_partial_fills_official_labels_and_restart_are_idempotent(tmp_path):
    s = create(tmp_path)
    at = START+15
    f = frame(at,"first")
    op = opportunity(f)
    with force_ready():
        s.capture(f, INFO, op, at)
        s.capture(f, INFO, op, at)
    assert s.snapshot()["candidates"] == 1
    assert all(r["cash_balance"] == 995 for r in s.snapshot()["rows"])
    s.close()
    s = create(tmp_path,at+1)
    assert s.start == START
    arrival = frame(at+1.01,"first",size=8,market=f.market)
    s.poll(arrival,at+1.01)
    s.poll(arrival,at+1.02)
    assert all(998 < r["cash_balance"] < 998.28 for r in s.snapshot()["rows"])
    assert not s.pending_labels(at+200)
    assert s.pending_labels(at+300) == ["first"]
    with pytest.raises(ValueError):
        s.settle("first","Down",at+301,"unofficial")
    s.settle("first","Down",at+301,OFFICIAL_SOURCE)
    s.settle("first","Down",at+310,OFFICIAL_SOURCE)
    with pytest.raises(ValueError):
        s.settle("first","Up",at+315,OFFICIAL_SOURCE)
    report = s.snapshot()
    assert (report["labeled"],report["comparable"])==(1,1)
    for a in report["rows"]:
        assert a["settled_trades"] == a["wins"] == 1
        assert a["fees"] == pytest.approx(.04902)
        assert a["realized_pnl"] == pytest.approx(4-1.72-a["fees"])
        assert a["cash_balance"] == pytest.approx(1000+a["realized_pnl"])
    s.close()


@pytest.mark.parametrize("problem", ["stale_source","wrong_token","wrong_condition","late","old_snapshot","changed_tick","changed_minimum"])
def test_bad_arrival_is_excluded_for_both_groups(tmp_path,problem):
    s = create(tmp_path); at = START+15
    f = frame(at,"first")
    with force_ready():
        s.capture(f, INFO, opportunity(f), at)
    arriving = frame(at+1.1,"first",market=f.market)
    book = arriving.quotes["Down"]
    if problem == "stale_source": book["source_ms"] = at*1000
    if problem == "wrong_token": book["token_id"] = "up"
    if problem == "wrong_condition": book["condition_id"] = "wrong"
    if problem == "old_snapshot": arriving=replace(arriving,snapshot_id=f.snapshot_id)
    if problem == "changed_tick": book["tick_size"]="0.1"
    if problem == "changed_minimum": book["min_order_size"]=80
    requests = []
    s.poll(arriving,at+(5 if problem == "late" else 1.1),lambda *args: requests.append(args))
    assert len(requests) == int(problem != "late")
    s.poll(arriving,at+5)
    s.settle("first","Down",at+301,OFFICIAL_SOURCE)
    report = s.snapshot()
    assert (report["no_evidence"], report["comparable"], report["labeled"]) == (1,0,1)
    assert all(r["settled_trades"]==0 and r["cash_balance"]==995 and r["unknown_reserved"]==5
               and r["realized_pnl"]==0 for r in report["rows"])
    s.close()


def test_price_skip_is_a_paired_zero_and_realized_drawdown_uses_matched_cost(tmp_path):
    s = create(tmp_path); at=START+1
    f=frame(at,"one")
    with force_ready(.4):
        s.capture(f,INFO,opportunity(f),at)
    s.poll(frame(at+1.01,"one",market=f.market),at+1.01)
    s.settle("one","Up",at+301,OFFICIAL_SOURCE)
    result=s.snapshot()
    a,b=result["rows"]
    assert result["comparable"]==1
    assert a["settled_trades"]==1 and a["wins"]==0 and a["max_drawdown"]==-a["realized_pnl"]>0
    assert b["settled_trades"]==0 and b["cash_balance"]==1000 and b["max_drawdown"]==0
    s.close()


def test_training_is_side_specific_and_only_uses_labels_known_at_each_trigger(tmp_path):
    s=create(tmp_path)
    for i in range(92):
        at=START+1+i*1900
        f=frame(at,str(i))
        s.capture(f,INFO,opportunity(f),at)
        s.poll(frame(at+1.01,str(i),market=f.market),at+1.01)
        s.settle(str(i),"Down" if i%5 else "Up",at+280,OFFICIAL_SOURCE)
    pred=s.snapshot()["latest"]
    assert pred["training_markets"]==91 and pred["validation_markets"]==31
    assert pred["ready"] and pred["p_est"] > pred["p_conservative"] > .50
    assert s.snapshot()["learning"]==90
    next_at=at+1900
    unknown_yet=frame(next_at,"label-much-later")
    s.capture(unknown_yet, INFO, opportunity(unknown_yet),next_at)
    s.settle(unknown_yet.market.round_id,"Up",next_at+3000,OFFICIAL_SOURCE)
    future=frame(next_at+1000,"future")
    s.capture(future,INFO,opportunity(future),future.observed_at)
    assert s.snapshot()["latest"]["training_markets"]==92
    up=frame(next_at+1900,"up",side="Up")
    s.capture(up,INFO,opportunity(up,side="Up"),up.observed_at)
    assert s.snapshot()["latest"]["training_markets"]==0
    assert s.snapshot()["latest"]["p_est"] is None
    s.close()


def test_replayed_triggers_before_start_or_after_arrival_do_not_become_trades(tmp_path):
    s=create(tmp_path)
    old=frame(START-1,"prior")
    s.capture(old,INFO,opportunity(old),START+1)
    new=frame(START+10,"after")
    s.capture(new,INFO,opportunity(new),START+500)
    s.settle("after","Up",START+300,OFFICIAL_SOURCE)
    fresh=frame(START+600,"fresh")
    s.capture(fresh,INFO,opportunity(fresh),fresh.observed_at)
    result=s.snapshot()
    assert (result["no_evidence"],result["candidates"],result["latest"]["training_markets"])==(1,2,0)
    s.close()
