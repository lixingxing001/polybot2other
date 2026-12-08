"""Offline forward smoke for the complete MAIN-R1 Paper system.

Use real runner, execution, risk, selector and cohort code with an explicit fake
public feed/exchange/resolver. No workers or funded/production APIs are started.
"""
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

from polybot2other import main_r1_paper as runner_module
from polybot2other.main_r1_execution import CANDIDATES
from polybot2other.models import MarketRound, Signal
from polybot2other.optimized_reference import SPOT
from polybot2other.shared_market_inputs import MarketInputs


@pytest.fixture
def forward_case(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=1800000000.)
    monkeypatch.setattr(time, "time", lambda: clock.now)
    base = clock.now
    source = tmp_path / "input"
    (source / "live-accounts").mkdir(parents=True)
    with sqlite3.connect(source / runner_module.SOURCE_FILES[0]) as conn:
        conn.execute("CREATE TABLE market_rounds(round_id,condition_id,up_token,down_token,target_price)")
    with sqlite3.connect(source / runner_module.SOURCE_FILES[1]) as conn:
        conn.execute("CREATE TABLE reference_ticks(channel,source_ms,received_ms,price,snapshot)")
        conn.execute("CREATE TABLE reference_validation(verified)")
    source_hashes = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in source.rglob("*.sqlite3")}
    config_path = Path(__file__).resolve().parents[1] / "deploy/main-r1-paper/main-r1.example.json"
    config = json.loads(config_path.read_text())

    class FakePublicExchange:
        def __init__(self, settings):
            assert not settings.live_trading_runtime_enabled
            assert not settings.managed_live_enabled
            self.closed = False

        def market_info(self, market, force=False):
            return {"fee_rate": .05, "fee_exponent": 1, "tick_size": "0.01"}

        def rest_book(self, token):
            raise AssertionError("Final-frame Paper path must not need a trading or REST book client here")

        def close(self):
            self.closed = True

    class FakeFeed:
        def __init__(self, source, exchange):
            self.ready = True
            self.frame_lag = .025  # Distinguish captured feature time from decision clock.
            self.depth = 1000.
            self.last_error = None
            self.rules, self.rules_checked_at = {}, 0.
            self.books = SimpleNamespace(health=lambda: {"ws_state": "fake-open"})
            refs = sqlite3.connect(":memory:")
            refs.execute("CREATE TABLE reference_ticks(channel,source_ms,received_ms,price,snapshot)")
            refs.executemany("INSERT INTO reference_ticks VALUES(?,?,?,?,?)", [
                (SPOT, (base+i)*1000, (base+i)*1000, 100+i*.00001, 0)
                for i in range(-700, 7201)
            ])
            refs.commit()
            self.references = SimpleNamespace(conn=refs, lock=RLock(), points=self.points)
            self.closed = False

        def points(self, channel, start, end):
            return self.references.conn.execute(
                "SELECT source_ms,price FROM reference_ticks WHERE channel=? AND source_ms BETWEEN ? AND ?",
                (channel, start, end)).fetchall()

        def capture(self):
            start = int(clock.now)//300*300
            market = MarketRound(f"btc-updown-5m-{start}", "BTC", float(start), float(start+300), 100.,
                                 condition_id=f"condition-{start}", up_token=f"up-{start}", down_token=f"down-{start}")
            observed = clock.now-self.frame_lag
            quotes = {}
            for side, token in (("Up", market.up_token), ("Down", market.down_token)):
                quotes[side] = {"token_id": token, "best_ask": .61, "best_bid": .59,
                                "asks": [{"price": .61, "size": self.depth}],
                                "bids": [{"price": .59, "size": 1000.}],
                                "source_ms": observed*1000, "received_ms": observed*1000,
                                "tick_size": "0.01", "min_order_size": 5.}
            reference = {"ready": self.ready, "protocol_verified": self.ready,
                         "latest": {SPOT: {"price": 100.15, "source_ms": observed*1000}}}
            return MarketInputs(market, reference,
                                {"chainlink": 100.15, "chainlink_updated_ms": observed*1000},
                                quotes, observed, f"fake-{observed}", None if self.ready else "reference unavailable")

        def start(self):
            raise AssertionError("The smoke test never starts network/worker threads")

        def close(self):
            if not self.closed:
                self.references.conn.close()
                self.closed = True

    class FakeResolver:
        def __init__(self):
            self.available = True
            self.calls = []

        def get_paper_position_resolution(self, market):
            round_id = market["round_id"]
            start = round_id.rsplit("-", 1)[-1]
            assert (market["condition_id"], market["up_token"], market["down_token"]) == (
                f"condition-{start}", f"up-{start}", f"down-{start}")
            self.calls.append(round_id)
            if not self.available:
                return None
            return {"market_slug": round_id, "price_source": "Gamma:outcomePrices",
                    "outcome": "Up", "final_price": 100.15, "target_price": 100.}

    monkeypatch.setattr(runner_module, "StrictTwapMarketClient", lambda *args: FakeResolver())
    instances = []

    def build(*, traded=False):
        instance = runner_module.MainR1Runner(
            source, tmp_path / "experiment", deepcopy(config), clock=lambda: clock.now,
            feed_factory=FakeFeed, exchange_factory=FakePublicExchange,
        )
        instances.append(instance)
        for engine in instance.engines.values():
            def evaluate(family, rule, market, reference, quotes, now, info, *, market_input=None):
                if traded:
                    return Signal("BTC", "Up", .9, .61, 15., "offline fixture"), .72
                return Signal("BTC", "NO_TRADE", 0., 0., 0., "fixture abstention"), None
            engine.signals.evaluate = Mock(side_effect=evaluate)
        return instance

    def cover(instance, *, partial=False, fail_once=None, start_offset=17):
        for offset in range(start_offset, 282, 2):
            clock.now = base+offset
            instance.feed.depth = 1000.
            if fail_once is not None and offset == start_offset:
                engine = instance.shadows[fail_once]
                original = engine.info_reader
                engine.info_reader = Mock(side_effect=ValueError("metadata temporarily unavailable"))
                try:
                    instance._drive_once()
                    assert engine.last_observation_valid is False
                finally:
                    engine.info_reader = original
            else:
                instance._drive_once()
            clock.now = base+offset+1.1
            instance.feed.depth = 4. if partial else 1000.
            for engine in instance.engines.values():
                engine.poll()
        instance.feed.depth = 1000.

    def resolve(instance, *, at=None):
        clock.now = base+301. if at is None else at
        return instance._settle_once()

    case = SimpleNamespace(clock=clock, base=base, build=build, cover=cover, resolve=resolve,
                           round_id=f"btc-updown-5m-{int(base)}", source_hashes=source_hashes)
    yield case
    for instance in reversed(instances):
        instance.close()
    assert source_hashes == {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in source_hashes}


def test_cold_portfolio_remains_flat_while_complete_zero_trade_shadows_keep_learning(forward_case):
    case = forward_case
    instance = case.build()
    case.cover(instance)
    assert instance.portfolio.store.paper_order_count() == 0
    assert all(engine.store.paper_order_count() == 0 for engine in instance.shadows.values())
    assert instance.selector.status()["cohorts"] == 0
    case.resolve(instance)
    assert case.round_id in instance.resolver.calls  # Resolution is requested even without a trade.
    assert instance.selector.status()["cohorts"] == 1
    assert instance.cohorts.snapshot()["counts"].get("LEARNED") == 1
    row = instance.portfolio.store.conn.execute("SELECT * FROM main_r1_selector_cohorts").fetchone()
    cohort = json.loads(row["payload_json"])
    assert set(cohort["arms"]) == set(CANDIDATES)
    assert all(arm["status"] == "NO_TRADE" and arm["pnl"] == 0 for arm in cohort["arms"].values())
    assert row["available_at"] == case.clock.now
    decision = instance.selector.status()["last_decision"]
    assert row["feature_time"] == decision["features"]["feature_time"]
    assert row["feature_time"] < decision["decision_at"]  # Captured frame time is not decision time.
    assert decision["candidate_key"] is None


def test_forward_partial_fills_use_actual_cost_but_requested_budget_denominator(forward_case):
    case = forward_case
    instance = case.build(traded=True)
    case.cover(instance, partial=True)
    assert instance.portfolio.store.paper_order_count() == 0  # Cold start is not a fallback to MAIN.
    for engine in instance.shadows.values():
        trade, = engine.store.open_trades()
        assert trade["shares"] == 2.
        assert engine.store.recent_paper_orders(1)[0]["status"] == "PARTIAL"
    case.resolve(instance)
    assert instance.selector.status()["cohorts"] == 1
    row = instance.portfolio.store.conn.execute("SELECT payload_json FROM main_r1_selector_cohorts").fetchone()
    cohort = json.loads(row[0])
    for name, arm in cohort["arms"].items():
        assert arm["requested_budget"] == 5.
        assert arm["shares"] == 2.
        assert arm["cost"] == pytest.approx(2*.61 + round(2*.05*.61*.39, 6))
        assert arm["pnl"] == pytest.approx(2.-arm["cost"])
        assert instance.shadows[name].pending_cash() == 2.
    case.clock.now += 61.
    for engine in instance.engines.values():
        engine.poll()
    status = instance.snapshot()
    assert status["portfolio"]["cash_balance"] == 1000.
    assert len(status["shadows"]) == 4
    assert all(row["cash_balance"] == pytest.approx(1000.+cohort["arms"][row["key"]]["pnl"])
               for row in status["shadows"])
    assert all(engine.pending_cash() == 0 for engine in instance.shadows.values())


def test_engine_caught_metadata_failure_excludes_common_cohort_instead_of_fake_zero_reward(forward_case):
    case = forward_case
    instance = case.build()
    case.cover(instance, fail_once="FAST")
    case.resolve(instance)
    assert instance.cohorts.snapshot()["counts"].get("EXCLUDED") == 1
    assert instance.selector.status()["cohorts"] == 0
    assert all(engine.store.paper_order_count() == 0 for engine in instance.shadows.values())


def test_first_frame_with_missing_history_waits_for_a_causal_classification(forward_case):
    case = forward_case
    instance = case.build()
    references = instance.feed.references.conn
    ticks = references.execute("SELECT * FROM reference_ticks").fetchall()
    references.execute("DELETE FROM reference_ticks")
    references.commit()
    case.clock.now = case.base+17.
    instance._drive_once()
    assert instance.selector.status()["last_decision"] is None
    assert instance.snapshot()["learning"]["waiting_features"]["reason"]
    assert all(engine.store.paper_order_count() == 0 for engine in instance.engines.values())
    references.executemany("INSERT INTO reference_ticks VALUES(?,?,?,?,?)", ticks)
    references.commit()
    case.cover(instance, start_offset=19)
    decision = instance.selector.status()["last_decision"]
    assert decision["decision_at"] == case.base+19.
    assert decision["features"]["feature_time"] > case.base+17.
    case.resolve(instance)
    assert instance.selector.status()["cohorts"] == 1
    assert instance.cohorts.snapshot()["counts"].get("LEARNED") == 1


def test_entry_window_and_unready_feed_wait_without_freezing_the_round_choice(forward_case):
    case = forward_case
    instance = case.build()
    case.clock.now = case.base+5.
    instance._drive_once()
    assert instance.selector.status()["decisions"] == 0
    instance.feed.ready = False
    case.clock.now = case.base+17.
    instance._drive_once()
    assert instance.selector.status()["decisions"] == 0
    assert all(engine.store.paper_order_count() == 0 for engine in instance.engines.values())
    instance.feed.ready = True
    case.cover(instance, start_offset=19)
    case.resolve(instance)
    assert instance.selector.status()["decisions"] == 1
    assert instance.selector.status()["cohorts"] == 1
    assert instance.selector.status()["last_decision"]["regime"] is not None


def test_legacy_in_flight_contract_keeps_unknown_halt_and_status_reads_are_read_only(forward_case):
    case = forward_case
    instance = case.build(traded=True)
    for engine in instance.shadows.values():
        engine.arrival_model = "r1-local-observation-v2"
    case.clock.now = case.base+17.
    instance._drive_once()
    assert all(engine.store.paper_order_count() == 1 for engine in instance.shadows.values())
    case.clock.now += 3.1  # No arrival evidence was captured inside the fixed window.
    for engine in instance.shadows.values():
        engine.poll()
    before = {name: (engine.store.conn.total_changes, engine.store.account(),
                     engine.store.recent_paper_orders(10)) for name, engine in instance.engines.items()}
    instance._account_snapshot = Mock(wraps=instance._account_snapshot)
    status = instance.snapshot()
    assert status["state"] == "learning_blocked"
    assert status["feed"]["ready"] is True  # Fresh data does not clear historical UNKNOWN evidence.
    assert status["learning"]["state"] == "blocked"
    assert status["execution_halted"] is False
    assert status["blocking"]["blocked_shadow_count"] == 4
    assert status["blocking"]["unknown_order_count"] == 4
    assert status["portfolio"]["trade_count"] == 0
    assert status["router"]["cohorts"] == 0
    assert instance._account_snapshot.call_count == 5
    for account in status["shadows"]:
        unknown, = account["execution"]["unknown_orders"]
        assert unknown["phase"] == "UNKNOWN"
        assert unknown["model"] == "r1-local-observation-v2"
        assert unknown["reason"]
        assert unknown["deadline_at"] == unknown["arrival_at"]+2.
        assert account["execution"]["unknown_order_count"] == 1
        assert account["risk"]["state"]["persistent_halts"] == ["unknown_order"]
    instance.snapshot()
    after = {name: (engine.store.conn.total_changes, engine.store.account(),
                    engine.store.recent_paper_orders(10)) for name, engine in instance.engines.items()}
    assert before == after  # GET/status does not retry, refund, settle, sample NAV or clear risk state.


def test_long_feed_readiness_gap_excludes_the_missed_common_window(forward_case):
    case = forward_case
    instance = case.build()
    instance.feed.ready = False
    case.clock.now = case.base+17.
    instance._drive_once()
    case.clock.now = case.base+35.
    instance._drive_once()
    assert instance.selector.status()["decisions"] == 0
    instance.feed.ready = True
    case.cover(instance, start_offset=41)
    case.resolve(instance)
    assert instance.selector.status()["decisions"] == 1
    assert instance.selector.status()["cohorts"] == 0
    assert instance.cohorts.snapshot()["counts"].get("EXCLUDED") == 1


def test_missing_receipt_releases_only_a_local_reserve_and_next_market_can_enter(forward_case):
    case = forward_case
    instance = case.build(traded=True)
    case.clock.now = case.base+17.
    instance._drive_once()
    for engine in instance.shadows.values():
        assert engine.store.reserved_cash() == 5.
    case.clock.now += 3.1
    for engine in instance.shadows.values():
        engine.recover()
        engine.poll()
        engine.poll()
        assert engine.store.reserved_cash() == 0
        assert engine.store.account()["cash_balance"] == 1000.
        assert engine.store.recent_paper_orders(1)[0]["status"] == "UNOBSERVED"
        assert engine.store.open_trade_count() == 0
    case.clock.now += 1
    instance._drive_once()
    assert all(engine.store.paper_order_count() == 1 for engine in instance.shadows.values())
    case.resolve(instance)
    assert instance.cohorts.snapshot()["counts"] == {"EXCLUDED": 1}
    assert "缺少到达盘口" in instance.cohorts.snapshot()["recent"][0]["reason"]
    assert instance.selector.status()["cohorts"] == 0
    assert instance.snapshot()["blocking"]["blocked_shadow_count"] == 0
    case.clock.now = case.base+317
    instance._drive_once()
    assert all(engine.store.paper_order_count() == 2 for engine in instance.shadows.values())
    case.clock.now += 1.2
    for engine in instance.shadows.values():
        engine.poll()
        assert engine.pending()[0]["phase"] == "CONFIRMING"


def test_evidence_for_all_four_fills_removes_need_for_later_entry_quotes(forward_case):
    case = forward_case
    instance = case.build(traded=True)
    case.clock.now = case.base+17
    instance._drive_once()
    case.clock.now += 1.2
    for engine in instance.shadows.values():
        engine.poll()
    case.clock.now += 1.
    instance._drive_once()
    assert instance.cohorts.snapshot()["counts"] == {"ALL_FILLED": 1}
    case.clock.now += 14.
    for engine in instance.shadows.values():
        engine.poll()
    case.resolve(instance)
    assert instance.selector.status()["cohorts"] == 1
    assert instance.portfolio.store.paper_order_count() == 0


def test_full_production_gates_lead_to_a_portfolio_fill_on_a_prospective_round(forward_case):
    case = forward_case
    instance = case.build(traded=True)
    references = instance.feed.references.conn
    with references:
        references.executemany("INSERT INTO reference_ticks VALUES(?,?,?,?,?)", (
            (SPOT, (case.base+i)*1000, (case.base+i)*1000, 100+i*.00001, 0)
            for i in range(7201, 26001)))
    # Entirely synthetic settled opportunities, made available after each round.
    # Only MAIN has a positive return after costs. Exercise the unmodified gates.
    for index in range(84):
        start = case.base+index*300
        case.clock.now = start+17
        frame = instance.feed.capture()
        decision = instance.selector.choose_for_entry(frame, start+280)
        assert decision["candidate_key"] is None
        arms = {k: {"status": "NO_TRADE", "requested_budget": 0., "cost": 0., "shares": 0., "pnl": 0.}
                for k in CANDIDATES}
        arms["MAIN"] = {"status": "SETTLED", "requested_budget": 5., "cost": 5., "shares": 8., "pnl": 3.}
        case.clock.now = start+301
        instance.selector.observe({"round_id": frame.market.round_id, "started_at": start, "ends_at": start+300,
            "regime": decision["regime"], "feature_time": frame.observed_at, "coverage_complete": True, "arms": arms})
    case.clock.now = case.base+84*300+17
    instance._drive_once()
    assert instance.selector.status()["last_decision"]["candidate_key"] == "MAIN"
    assert instance.portfolio.store.paper_order_count() == 1
    case.clock.now += 1.2
    instance.portfolio.poll()
    case.clock.now += 13.
    instance.portfolio.poll()
    assert instance.portfolio.store.open_trade_count() == 1


def test_result_first_available_after_restart_is_never_backdated_to_market_end(forward_case):
    case = forward_case
    instance = case.build()
    case.cover(instance)
    instance.resolver.available = False
    case.resolve(instance)
    assert instance.selector.status()["cohorts"] == 0
    decision_before = instance.selector.status()["last_decision"]
    instance.close()
    case.clock.now = case.base+420.
    resumed = case.build()
    assert resumed.selector.status()["cohorts"] == 0
    assert resumed.selector.status()["last_decision"] == decision_before
    case.resolve(resumed, at=case.clock.now)
    assert resumed.selector.status()["cohorts"] == 1
    row = resumed.portfolio.store.conn.execute("SELECT * FROM main_r1_selector_cohorts").fetchone()
    assert row["ends_at"] == case.base+300.
    assert row["available_at"] == case.base+420.
    assert row["available_at"] > row["ends_at"]
    assert resumed.selector.status()["last_decision"] == decision_before
