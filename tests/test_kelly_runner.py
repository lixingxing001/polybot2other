"""Offline end-to-end Paper evidence, with no real feed, wallet or trade API."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
from threading import RLock
from types import SimpleNamespace
import time
from unittest.mock import Mock

import pytest

from polybot2other import kelly_paper as runner
from polybot2other.kelly_model import KellyModel
from polybot2other.models import MarketRound, Signal
from polybot2other.optimized_reference import SPOT, TWAP
from polybot2other.shared_market_inputs import MarketInputs


@pytest.fixture
def case(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=1800000000.)
    monkeypatch.setattr(time, "time", lambda: clock.now)
    base = clock.now
    source = tmp_path/"source"
    (source/"live-accounts").mkdir(parents=True)
    with sqlite3.connect(source/runner.r1.SOURCE_FILES[0]) as c:
        c.execute("CREATE TABLE market_rounds(round_id,condition_id,up_token,down_token,target_price)")
    with sqlite3.connect(source/runner.r1.SOURCE_FILES[1]) as c:
        c.execute("CREATE TABLE reference_ticks(channel,source_ms,received_ms,price,snapshot)")
        c.execute("CREATE TABLE reference_validation(verified)")
    source_hashes = {p:hashlib.sha256(p.read_bytes()).hexdigest() for p in source.rglob("*.sqlite3")}
    r1_fingerprint = runner.r1.runtime_fingerprint()
    config = json.loads((Path(__file__).resolve().parents[1]/"deploy/main-r1-paper/main-r1.example.json").read_text())
    config["strategy_id"] = runner.KEY

    class Exchange:
        def __init__(self, settings):
            assert not settings.live_trading_runtime_enabled and not settings.managed_live_enabled
            self.closed = False
        def market_info(self, market, force=False):
            return {"fee_rate":.05,"fee_exponent":1,"tick_size":"0.01"}
        def rest_book(self, token):
            raise AssertionError("Frozen-frame test must never call any external endpoint")
        def close(self):
            self.closed = True

    class Feed:
        def __init__(self, source, exchange):
            self.ready = True;self.depth=1000.;self.lag=.025;self.last_error=None
            self.rules={};self.rules_checked_at=0.;self.closed=False
            self.books=SimpleNamespace(health=lambda:{"ws_state":"offline-test"})
            self.references=SimpleNamespace(lock=RLock())
        def capture(self):
            start=int(clock.now)//300*300
            market=MarketRound(f"btc-updown-5m-{start}","BTC",float(start),float(start+300),100.,
                condition_id=f"c-{start}",up_token=f"up-{start}",down_token=f"down-{start}")
            observed=clock.now-self.lag
            quotes={side:{"token_id":token,"best_ask":.61,"best_bid":.59,
                "asks":[{"price":.61,"size":self.depth}],"bids":[{"price":.59,"size":1000.}],
                "source_ms":observed*1000,"received_ms":observed*1000,"tick_size":"0.01","min_order_size":5.}
                for side,token in (("Up",market.up_token),("Down",market.down_token))}
            reference={"ready":self.ready,"protocol_verified":self.ready,"latest":{
                SPOT:{"price":100.15,"source_ms":observed*1000},TWAP:{"price":100.1,"source_ms":observed*1000}}}
            return MarketInputs(market,reference,{"chainlink":100.15,"chainlink_updated_ms":observed*1000},
                quotes,observed,f"offline-{observed}",None if self.ready else "test missing reference")
        def start(self):
            raise AssertionError("No background workers in this offline test")
        def close(self):
            self.closed=True

    class Resolver:
        def __init__(self, *args):
            self.available=True;self.outcome="Up";self.calls=[]
        def get_resolution(self, rid):
            self.calls.append(rid)
            return {"market_slug":rid,"price_source":"Gamma:outcomePrices","outcome":self.outcome,
                    "final_price":100.15,"target_price":100.} if self.available else None

    class SyntheticReadyModel(KellyModel):
        # This deliberately bypasses evidence only inside tests to exercise
        # inherited reserve/arrival/confirmation/settlement with realistic cash.
        def _prediction(self,*args,**kwargs):
            p=super()._prediction(*args,**kwargs)
            return {**p,"ready":True,"p_est":.8,"p_conservative":getattr(self,"test_conservative",.7),"reason":"SYNTHETIC TEST ONLY"}

    instances=[]
    limits = tmp_path / "settings.json"
    limits.write_text('{"limit_usd": 5}')
    def build(*,ready=False,path=None,cfg=None,conservative=.7):
        instance=runner.KellyRunner(source,path or tmp_path/"kelly",deepcopy(cfg or config),clock=lambda:clock.now,
            feed_factory=Feed,exchange_factory=Exchange,resolver_factory=Resolver,limit_file=limits,
            model_factory=SyntheticReadyModel if ready else KellyModel)
        instances.append(instance)
        if ready:
            instance.model.test_conservative=conservative
        instance.signal_engine.signal=Mock(return_value=Signal("BTC","Up",.9,.61,15.,"synthetic signal"))
        return instance
    yield SimpleNamespace(build=build,clock=clock,base=base,config=config,tmp=tmp_path,
        source=source,source_hashes=source_hashes,round_id=f"btc-updown-5m-{int(base)}")
    for instance in reversed(instances):
        instance.close()
    assert source_hashes=={p:hashlib.sha256(p.read_bytes()).hexdigest() for p in source_hashes}
    assert runner.r1.runtime_fingerprint()==r1_fingerprint


def test_cold_start_records_one_candidate_and_official_label_without_orders(case):
    instance=case.build()
    case.clock.now=case.base+17
    instance._drive_once()
    observation=instance.model.get(case.round_id)
    assert observation and observation["p_est"] is None and observation["ready"] is False
    assert observation["decision_at"]<observation["recorded_at"]
    assert all(e.store.paper_order_count()==0 for e in instance.engines.values())
    case.clock.now+=2;instance._drive_once()
    assert instance.model.snapshot()["observations"]==1
    assert instance.model.get(case.round_id)==observation
    case.clock.now=case.base+301
    instance._settle_once()
    labeled=instance.model.get(case.round_id)
    assert labeled["outcome"]=="Up" and labeled["label_source"]=="Gamma:outcomePrices"
    assert labeled["label_observed_at"]==case.clock.now
    assert labeled["prediction"]==observation["prediction"]
    status=instance.snapshot()
    assert status["mode"]=="PAPER_ONLY" and status["live_enabled"] is False
    assert status["model"]["settled"]==1
    assert all(a["cash_balance"]==1000 for a in status["accounts"])


def test_three_accounts_share_opportunity_and_actual_execution_costs(case):
    instance=case.build(ready=True)
    case.clock.now=case.base+17
    instance._drive_once()
    submitted=[]
    for engine in instance.engines.values():
        order,=engine.pending();submitted.append(order)
        assert order["amount"]==5
        assert engine.store.account()["cash_balance"]==995
        assert engine.store.reserved_cash()==5
    assert len({o["r1_decision"]["opportunity"]["snapshot_id"] for o in submitted})==1
    assert len({o["r1_decision"]["opportunity"]["decision_at"] for o in submitted})==1
    case.clock.now=case.base+18.1
    instance._poll_once()
    for engine in instance.engines.values():
        pending,=engine.pending()
        assert pending["phase"]=="CONFIRMING"
        assert pending["fill"]["cash"]<=5
    case.clock.now+=12.1
    instance._poll_once()
    for engine in instance.engines.values():
        trade,=engine.store.open_trades()
        assert trade["entry_price"]==pytest.approx(.61,abs=1e-6)
        assert trade["stake"]==pytest.approx(trade["shares"]*.61+round(trade["shares"]*.05*.61*.39,6),abs=2e-6)
        assert engine.store.reserved_cash()==0
    case.clock.now=case.base+301
    instance._settle_once()
    for engine in instance.engines.values():
        assert engine.store.open_trade_count()==0
        trade=engine.store.conn.execute("SELECT * FROM trades").fetchone()
        assert trade["status"]=="SETTLED"
        assert trade["pnl"]==pytest.approx(trade["shares"]-trade["stake"])
        assert engine.pending_cash()==pytest.approx(trade["shares"])
    case.clock.now+=61;instance._poll_once()
    status=instance.snapshot()
    assert all(a["settled_rounds"]==1 and a["wins"]==1 for a in status["accounts"])
    assert all(a["cash_balance"]==pytest.approx(1000+a["realized_pnl"]) for a in status["accounts"])


def test_fractional_amounts_requote_separately_instead_of_scaling_one_fill(case):
    instance=case.build(ready=True,conservative=.635)
    case.clock.now=case.base+17;instance._drive_once()
    amounts={name:engine.pending()[0]["amount"] for name,engine in instance.engines.items()}
    assert amounts["fixed"]==amounts["kelly_025"]==5
    assert 3.1<amounts["kelly_010"]<5
    case.clock.now=case.base+18.1;instance._poll_once()
    case.clock.now+=12.1;instance._poll_once()
    trades={name:engine.store.open_trades()[0] for name,engine in instance.engines.items()}
    assert trades["kelly_010"]["stake"]<trades["fixed"]["stake"]
    for name,trade in trades.items():
        assert trade["stake"]<=amounts[name]
        assert trade["stake"]==pytest.approx(trade["shares"]*.61+round(trade["shares"]*.05*.61*.39,6),abs=2e-6)


def test_restart_keeps_first_opportunity_and_never_retries_it(case):
    instance=case.build()
    case.clock.now=case.base+17;instance._drive_once()
    first=instance.model.get(case.round_id);run=deepcopy(instance.run)
    instance.close()
    case.clock.now+=3
    resumed=case.build()
    assert resumed.run==run and resumed.model.get(case.round_id)==first
    resumed._drive_once()
    assert resumed.model.snapshot()["observations"]==1
    assert all(e.store.paper_order_count()==0 for e in resumed.engines.values())


def test_config_change_refuses_existing_run_without_touching_data(case):
    instance=case.build();instance.close()
    campaign=(case.tmp/"kelly/campaign.json").read_bytes()
    change=deepcopy(case.config);change["base_main"]["min_edge"]+=.001
    with pytest.raises(ValueError,match="Frozen"):
        case.build(cfg=change)
    assert (case.tmp/"kelly/campaign.json").read_bytes()==campaign


def test_foreign_main_r1_wallet_is_rejected_without_resetting_it(case):
    instance=case.build();instance.close()
    path=case.tmp/"kelly/fixed/paper.sqlite3"
    with sqlite3.connect(path) as c:
        c.execute("UPDATE main_r1_identity SET strategy_id='MAIN_R1_ADAPTIVE_PAPER_V1'")
    before=path.read_bytes()
    with pytest.raises(ValueError,match="belong"):
        case.build()
    assert path.read_bytes()==before


def test_unavailable_reference_does_not_consume_market_or_fabricate_label(case):
    instance=case.build();case.clock.now=case.base+17;instance.feed.ready=False
    instance._drive_once()
    assert instance.model.snapshot()["observations"]==0
    instance.feed.ready=True;case.clock.now+=2;instance._drive_once()
    assert instance.model.snapshot()["observations"]==1
    instance.resolver.available=False;case.clock.now=case.base+301;instance._settle_once()
    assert instance.model.get(case.round_id)["outcome"] is None
    assert instance.model.snapshot()["settled"]==0


def finish_ready_round(instance, case):
    case.clock.now=case.base+17;instance._drive_once()
    case.clock.now=case.base+18.1;instance._poll_once()
    case.clock.now+=12.1;instance._poll_once()
    case.clock.now=case.base+301;instance._settle_once()


@pytest.mark.parametrize("missing",["attempt","unknown","unsettled","official_label"])
def test_common_comparison_excludes_any_incomplete_arm_without_erasing_actual_history(case,missing):
    instance=case.build(ready=True)
    finish_ready_round(instance,case)
    before=instance._comparison()
    assert before["qualified_opportunities"]==before["complete_opportunities"]==1
    db=instance.engines["kelly_025"].store.conn
    with db:
        if missing=="attempt":
            db.execute("DELETE FROM kelly_opportunities")
        elif missing=="unknown":
            db.execute("UPDATE paper_sim_orders SET phase='UNKNOWN'")
        elif missing=="unsettled":
            db.execute("UPDATE trades SET status='OPEN',pnl=NULL")
        else:
            with instance.model.conn:
                instance.model.conn.execute("UPDATE kelly_probability_observations SET outcome=NULL")
    result=instance._comparison()
    assert result["complete_opportunities"]==0 and result["incomplete_opportunities"]==1
    assert all(row["settled_trades"]==0 and row["pnl"]==0 and row["win_rate"] is None for row in result["rows"])
    assert instance.engines["fixed"].store.conn.execute("SELECT COUNT(*) FROM trades WHERE status='SETTLED'").fetchone()[0]==1


def test_known_risk_skip_is_zero_allocation_not_missing_or_fake_win(case):
    instance=case.build(ready=True)
    skipped=instance.engines["kelly_025"]
    original=skipped.risk_checkpoint
    def blocked(*args,**kwargs):
        return {**original(*args,**kwargs),"allowed":False,"budget":0,"reason":"exposure_limit"}
    skipped.risk_checkpoint=blocked
    finish_ready_round(instance,case)
    result=instance._comparison()
    assert result["complete_opportunities"]==1 and result["incomplete_opportunities"]==0
    row=next(r for r in result["rows"] if r["key"]=="kelly_025")
    assert row["no_entry"]==1 and row["settled_trades"]==0 and row["pnl"]==0 and row["win_rate"] is None


def test_unknown_arrival_survives_restart_with_reserved_cash(case):
    instance=case.build(ready=True)
    case.clock.now=case.base+17;instance._drive_once()
    case.clock.now=case.base+21;instance._poll_once()
    for e in instance.engines.values():
        assert e.store.reserved_cash()==5
        assert e.store.conn.execute("SELECT phase FROM paper_sim_orders").fetchone()[0]=="UNKNOWN"
    instance.close()
    resumed=case.build(ready=True)
    resumed._drive_once()
    for e in resumed.engines.values():
        assert e.store.paper_order_count()==1
        assert e.store.reserved_cash()==5 and e.store.account()["cash_balance"]==995
        assert e.store.conn.execute("SELECT phase FROM paper_sim_orders").fetchone()[0]=="UNKNOWN"
    assert resumed.snapshot()["state"]=="execution_blocked"


def test_wallet_parent_symlink_cannot_escape_independent_campaign(case):
    instance=case.build();instance.close()
    directory=case.tmp/"kelly/fixed"
    outside=case.tmp/"outside"
    directory.rename(outside)
    directory.symlink_to(outside,target_is_directory=True)
    before=(outside/"paper.sqlite3").read_bytes()
    with pytest.raises(ValueError,match="escaped|symlink|independent"):
        case.build()
    assert (outside/"paper.sqlite3").read_bytes()==before


def test_technical_skip_is_not_counted_as_known_zero_allocation(case):
    instance=case.build(ready=True)
    skipped=instance.engines["kelly_025"]
    original=skipped.risk_checkpoint
    def unavailable(*args,**kwargs):
        return {**original(*args,**kwargs),"allowed":False,"budget":0,"nav":None,
                "valuation_status":"unavailable","reason":"test missing valuation evidence"}
    skipped.risk_checkpoint=unavailable
    finish_ready_round(instance,case)
    result=instance._comparison()
    assert result["qualified_opportunities"]==1 and result["complete_opportunities"]==0
    assert result["incomplete_opportunities"]==1


def test_proven_rounding_only_partial_fill_preserves_cash_round_lock_and_old_halt(case):
    instance=case.build(ready=True)
    case.clock.now=case.base+17;instance._drive_once()
    engine=instance.engines["kelly_025"]
    order,=engine.pending()
    engine.guard.halt("test_existing_halt",now=case.clock.now)
    capture=instance.feed.capture
    def dust_frame():
        frame=capture()
        price=order["limit"]
        frame.quotes["Up"].update(best_ask=price,
            asks=[{"price":price,"size":.000002}])
        return frame
    instance.feed.capture=dust_frame
    case.clock.now=case.base+18.1;instance._poll_once()
    arrived,=engine.pending()
    fill=arrived["fill"]
    assert fill["shares"]==.000001 and fill["cash"]==.000001
    detail=engine.snapshot()["kelly"]["last_attempt"]["detail"]["actual_arrival"]
    assert detail["fraction_check"]=="rounding_only"
    assert detail["actual_fraction_drift"] is True
    proof=detail["quantization"]
    assert proof["unrounded_cash"]<=proof["unrounded_allowed_cash"]
    assert abs(proof["cash_rounding_delta"])<=proof["cash_rounding_bound"]
    assert engine.guard.snapshot()["persistent_halts"]==["test_existing_halt"]
    assert engine.store.conn.execute("SELECT state FROM main_r1_round_locks").fetchone()[0]=="CONSUMED"
    case.clock.now+=12.1;instance._poll_once()
    trade=engine.store.conn.execute("SELECT * FROM trades WHERE status='OPEN'").fetchone()
    assert trade is not None  # Shared display helpers intentionally hide dust.
    assert trade["shares"]==fill["shares"] and trade["stake"]==fill["cash"]
    assert engine.store.reserved_cash()==0
    assert engine.guard.snapshot()["persistent_halts"]==["test_existing_halt"]
    case.clock.now=case.base+301;instance._settle_once()
    settled=engine.store.conn.execute("SELECT * FROM trades").fetchone()
    assert settled["status"]=="SETTLED"
    assert settled["pnl"]==pytest.approx(fill["shares"]-fill["cash"])


def test_new_paper_limit_is_frozen_on_order_and_survives_restart(case):
    settings = case.tmp / "settings.json"
    settings.unlink()  # Same $10 default as a new deployment.
    inst = case.build(ready=True, conservative=.635)
    case.clock.now=case.base+17
    inst._drive_once()
    orders = {name: e.pending()[0] for name,e in inst.engines.items()}
    assert orders["fixed"]["amount"] == 10
    assert 0 < orders["kelly_010"]["amount"] < orders["kelly_025"]["amount"] < 10
    assert all(o["r1_decision"]["opportunity"]["paper_limit"] == 10 for o in orders.values())
    assert all(o["amount"] <= o["r1_decision"]["risk"]["remaining_risk_budget"] for o in orders.values())
    inst.close()
    settings.write_text('{"limit_usd": 2}')
    newer = case.build(ready=True)
    store = newer.engines["fixed"].store
    assert store.reserved_cash() == 10
    phase, payload = store.conn.execute("SELECT phase,payload FROM paper_sim_orders").fetchone()
    # The pre-existing restart policy retains unobserved orders as UNKNOWN.
    assert phase == "UNKNOWN" and json.loads(payload)["amount"] == 10


def test_changing_limit_before_arrival_does_not_resize_prior_order(case):
    settings = case.tmp / "settings.json"
    settings.unlink()
    instance = case.build(ready=True)
    case.clock.now = case.base + 17
    instance._drive_once()
    settings.write_text('{"limit_usd": 2}')
    case.clock.now += 1.1
    instance._poll_once()
    pending, = instance.engines["fixed"].pending()
    assert pending["phase"] == "CONFIRMING" and 2 < pending["fill"]["cash"] <= 10


def test_saved_paper_limit_reaches_all_three_accounts(case):
    (case.tmp/"settings.json").write_text('{"limit_usd": 4}')
    instance=case.build(ready=True)
    case.clock.now = case.base + 17
    instance._drive_once()
    for engine in instance.engines.values():
        order, = engine.pending()
        assert order["amount"] == 4
        assert order["r1_decision"]["risk"]["paper_limit"] == 4


def test_budget_bridge_only_accepts_exact_deployed_sources_and_seals_runtime(case):
    import polybot2other.paper_kelly_budget_policy as policy
    current = {"runtime":deepcopy(runner.fingerprint()), "model_policy":"unchanged"}
    old = deepcopy(current)
    for name,(before,after) in policy.RELEASE.items():
        current["runtime"]["source_sha256"][policy.PREFIX+name]=after
        old["runtime"]["source_sha256"][policy.PREFIX+name]=before
    for name in ("paper_kelly_budget_policy.py","split_settings.py"):
        old["runtime"]["source_sha256"].pop(policy.PREFIX+name)
    saved = {**old,"config_id":hashlib.sha256(json.dumps(old,sort_keys=True,allow_nan=False).encode()).hexdigest()}
    policy.verify_upgrade(case.tmp,saved,current)
    seal = case.tmp/"paper-budget-policy.json"
    original = seal.read_bytes()
    policy.verify_upgrade(case.tmp,saved,current)
    assert seal.read_bytes()==original
    wrong=deepcopy(current)
    wrong["runtime"]["source_sha256"][policy.PREFIX+"kelly_model.py"]="other"
    with pytest.raises(ValueError,match="Frozen"):
        policy.verify_upgrade(case.tmp,saved,wrong)
    wrong=deepcopy(current)
    wrong["runtime"]["source_sha256"][policy.PREFIX+"kelly_execution.py"]="other"
    with pytest.raises(ValueError,match="Frozen"):
        policy.verify_upgrade(case.tmp,saved,wrong)
    assert seal.read_bytes()==original


def arm_expensive_quote(case):
    bot = case.build(ready=True, conservative=.5)
    original = bot.model._prediction
    bot.model._prediction = lambda *args, **kw: {**original(*args, **kw), "estimator": "bucket"}
    case.clock.now = case.base+17
    bot._drive_once()
    assert bot.watches.snapshot()["waiting"] == 1
    assert all(e.store.paper_order_count() == 0 for e in bot.engines.values())
    return bot


def replace_watch_book(instance, *, spot=100.1, ask=.39, size=1000, stale=False):
    original = instance.feed.capture
    def capture():
        frame = original()
        for side, book in frame.quotes.items():
            if side == "Up":
                book.update(best_bid=ask-.01, best_ask=ask, asks=[{"price": ask, "size": size}],
                            bids=[{"price": ask-.01, "size": 1000.}])
                if stale:
                    book["received_ms"] -= 5000
        frame.reference["latest"][SPOT]["price"] = spot
        return frame
    instance.feed.capture = capture


def test_watched_pullback_survives_restart_fills_once_and_keeps_original_training_row(case):
    bot = arm_expensive_quote(case)
    origin = bot.model.get(case.round_id)
    bot.close()
    bot = case.build(ready=True)
    replace_watch_book(bot, size=9.)
    case.clock.now += 10
    bot._drive_once()
    bot._drive_once()
    assert bot.watches.snapshot()["triggered"] == 1
    for engine in bot.engines.values():
        order, = engine.pending()
        assert order["amount"] <= .39*9
        assert order["r1_decision"]["opportunity"]["origin_decision_at"] == origin["decision_at"]
    assert bot.model.get(case.round_id) == origin
    case.clock.now += 1.2
    bot._poll_once()
    case.clock.now += 14
    bot._poll_once()
    assert all(e.store.open_trade_count() == 1 for e in bot.engines.values())
    shadow = bot.snapshot()["pullback_shadow"]
    assert (shadow["candidates"], shadow["learning"], shadow["comparable"]) == (1, 1, 0)
    assert "pullback_shadow_poll" not in bot.errors
    case.clock.now = case.base + 302
    bot._settle_once()
    assert bot.shadow.snapshot()["labeled"] == 1
    bot.close()
    restarted = case.build(ready=True)
    assert restarted.shadow.snapshot() == {**shadow, "labeled": 1}


@pytest.mark.parametrize("reason, advance, spot", [
    ("REVERSED", 4, 99.9), ("REVERSED", 4, 99.99), ("REVERSED", 4, 100.0), ("EXPIRED", 61, 100.1)
])
def test_pullback_cancellation_is_terminal_and_creates_no_order(case, reason, advance, spot):
    bot = arm_expensive_quote(case)
    replace_watch_book(bot, spot=spot)
    case.clock.now += advance
    bot._drive_once()
    assert bot.watches.snapshot()["latest"]["status"] == reason
    bot._drive_once()
    assert all(e.store.paper_order_count() == 0 for e in bot.engines.values())
    assert bot.watches.terminal_skips() == {case.round_id}


def test_watch_waits_for_fresh_quotes_and_never_uses_reduced_settings_as_larger_order(case):
    bot = arm_expensive_quote(case)
    capture = bot.feed.capture
    replace_watch_book(bot, stale=True)
    case.clock.now += 3
    bot._drive_once()
    assert bot.watches.snapshot()["waiting"] == 1
    bot.feed.capture = capture
    replace_watch_book(bot)
    bot.limit_file.write_text('{"limit_usd": 3}')
    case.clock.now += 3
    bot._drive_once()
    assert all(e.pending()[0]["amount"] <= 3 for e in bot.engines.values())


def test_early_frame_leaves_round_open_for_valid_candidate(case):
    bot = case.build()
    case.clock.now = case.base+14.9
    bot._drive_once()
    assert not bot.model.get(case.round_id)
    case.clock.now += .3
    bot._drive_once()
    assert bot.model.get(case.round_id)


def test_new_order_requests_a_fresh_receipt_within_original_deadline(case):
    bot = case.build(ready=True)
    case.clock.now = case.base+17
    bot._drive_once()
    bot.feed.request_arrival_book = Mock()
    bot.feed.lag = 4
    case.clock.now += 1.1
    bot._poll_once()
    assert bot.feed.request_arrival_book.call_count == 3
    assert all(e.pending()[0]["phase"] == "IN_FLIGHT" for e in bot.engines.values())
    bot.feed.lag = .025
    case.clock.now += .3
    bot._poll_once()
    assert all(e.pending()[0]["phase"] == "CONFIRMING" for e in bot.engines.values())


def test_paper_v2_public_book_preserves_wire_age_empty_side_and_token_identity(case):
    obj = object.__new__(runner.KellyPublicExchange)
    obj._reader = Mock()
    obj._reader.settings.clob_url = "https://example.test"
    raw = {"version":"v2", "market":"condition", "asset_id":"abc", "timestamp":str(case.clock.now*1000-1500),
           "tick_size":"0.01","min_order_size":"5", "bids":[],
           "asks":[{"price":".44","size":"5"},{"price":".40","size":"10"}]}
    obj._reader.http.get.return_value.json.return_value = raw
    book = obj.observation_book("abc")
    assert book["best_bid"] is None and book["best_ask"] == .40 and book["received_ms"]-book["source_ms"] == 1500
    with pytest.raises(ValueError):
        obj.rest_book("abc")
    raw["bids"] = [{"price":".39","size":"5"}]
    assert obj.rest_book("abc")["best_bid"] == .39
    for wrong in ({"version":"future"}, {"asset_id":"wrong"}, {"timestamp":str(case.clock.now*1000-4000)},
                  {"bids":[{"price":".45","size":"8"}]}):
        obj._reader.http.get.return_value.json.return_value = {**raw, **wrong}
        with pytest.raises(ValueError):
            obj.rest_book("abc")
