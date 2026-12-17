import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from polybot2other.kelly_observer_quotes import ObserverQuotes
from polybot2other.models import MarketRound
from polybot2other.paper_kelly_observer import (
    IDENTITY, SOURCE, KellyPublicExchange, Observer, encode, publish, source_connection,
)
from polybot2other.web import Handler


START = 1_800_000_000.
RUN = {"config_id": "source-v1", "start_at": START-300, "config": {"mode": "PAPER_ONLY",
       "strategy_id": SOURCE, "base_main": {"min_edge": .03, "max_entry_price": .81}}}


class PublicBooks:
    def __init__(self, clock):
        self.clock = clock
        self.ask, self.size, self.age, self.receipt_lag = .61, 100, 0, 0
        self.calls = []
        self.rate = .06

    def market_info(self, market):
        return {"fee_rate": self.rate, "fee_exponent": 1., "tick_size": "0.01"}

    def entry(self, market, side, token):
        return self.market_info(market), self.rest_book(token)

    def rest_book(self, token):
        self.calls.append((self.clock[0], token))
        return {"token_id": token, "condition_id": "C", "tick_size": "0.01", "min_order_size": 5, "best_ask": self.ask,
                "best_bid": self.ask-.01, "bids": [{"price": self.ask-.01, "size": self.size}],
                "asks": [{"price": self.ask, "size": self.size}],
                "source_ms": (self.clock[0]-self.age)*1000, "received_ms": (self.clock[0]-self.receipt_lag)*1000}


@pytest.fixture
def case(tmp_path):
    source_path = tmp_path / "signals.sqlite3"
    with closing(sqlite3.connect(source_path)) as writer:
        writer.executescript("""
            CREATE TABLE kelly_probability_identity(id INTEGER PRIMARY KEY,identity TEXT);
            CREATE TABLE kelly_probability_observations(round_id TEXT PRIMARY KEY,decision_at REAL,
                ends_at REAL,side TEXT,snapshot_id TEXT,signal_family TEXT,provenance_json TEXT,
                outcome TEXT,label_observed_at REAL,label_source TEXT,quote_cost REAL,raw_score REAL,recorded_at REAL);
        """)
        writer.execute("INSERT INTO kelly_probability_identity VALUES(1,?)", (IDENTITY,))
        writer.commit()
        clock = [START]
        exchange = PublicBooks(clock)
        with closing(source_connection(source_path)) as source, closing(sqlite3.connect(tmp_path/"own.db")) as db:
            observer = Observer(db, source, RUN, exchange, lambda:clock[0])
            yield observer, writer, clock, exchange


def add(writer, round_id="r1", at=START, config_id="source-v1", side="Up"):
    market = {"round_id": round_id, "symbol": "BTC", "started_at": at-90, "ends_at": at+210,
              "target_price": 60000, "up_token": "U", "down_token": "D", "condition_id": "C"}
    record = {"config_id": config_id, "signal": {"side": side, "entry_price": .61, "confidence": .82},
              "market": market, "fee_rate": .06, "fee_exponent": 1.}
    with writer:
        writer.execute("INSERT INTO kelly_probability_observations VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL,?,?,?)",
                       (round_id, at, market["ends_at"], side, "snapshot-"+round_id, "MAIN", encode(record),.62,.82,at))


@pytest.mark.parametrize("won,partial", [(True,False),(False,False),(True,True)])
def test_forward_execution_fee_settlement_restart(case, won, partial):
    observer, writer, clock, exchange = case
    add(writer, "old", START-1)
    add(writer)
    observer.step()
    assert observer.summary()["signals"] == observer.summary()["attempts"] == 1
    assert observer.summary()["available"] == 990
    observer.step()
    assert len(exchange.calls) == 1
    clock[0] += 1.25
    reopened = Observer(observer.db, observer.source, RUN, exchange, lambda:clock[0])
    if partial:
        exchange.size = 4
    reopened.step()
    row = reopened.db.execute("SELECT * FROM observations").fetchone()
    fill = json.loads(row["fill"])
    assert fill["full"] is not partial
    assert row["state"] == "OPEN" and row["cost"] <= 10_000_000 and row["fees"] > 0
    if partial:
        assert row["quantity"] == 2_000_000
    assert row["cost"] == round((fill["notional"]+fill["fee"])*1e6)
    arrival = json.loads(row["arrival_book"])
    assert arrival["received_ms"]/1000 >= row["due"] and arrival["token_id"] == "U"
    clock[0] = START + 215
    outcome = "Up" if won else "Down"
    for label_source, label_at in [("unofficial",clock[0]),("Gamma:outcomePrices",clock[0]+10)]:
        with writer:
            writer.execute("UPDATE kelly_probability_observations SET outcome=?,label_source=?,label_observed_at=?",
                           (outcome, label_source, label_at))
        reopened.step()
        assert reopened.summary()["settled"] == 0
    with writer:
        writer.execute("UPDATE kelly_probability_observations SET label_observed_at=?", (clock[0],))
    reopened.step()
    reopened.step()
    actual = reopened.snapshot()
    expected = ((row["quantity"] if won else 0)-row["cost"])/1e6
    assert actual["recent"][0]["pnl"] == expected
    assert actual["summary"]["pnl"] == expected
    assert actual["summary"]["available"] == pytest.approx(1000 + expected)
    assert actual["summary"]["signals"] == actual["summary"]["settled"] == 1


@pytest.mark.parametrize("problem,expected", [("price","UNFILLED"),("receipt","NO_EVIDENCE"),
                                              ("late","NO_EVIDENCE"),("source","NO_EVIDENCE")])
def test_arrival_must_have_independent_timely_fill_evidence(case,problem,expected):
    observer, writer, clock, ex = case
    add(writer, side="Down")
    observer.step()
    clock[0] += 1.1
    if problem == "price":
        ex.ask = .90
    if problem == "receipt":
        ex.receipt_lag = .8
    if problem == "source":
        ex.age = 4
    if problem == "late":
        clock[0] += 3
    observer.step()
    clock[0] += 4
    observer.step()
    status = observer.snapshot()
    assert status["recent"][0]["state"] == expected and status["recent"][0]["pnl"] is None
    assert status["summary"]["available"] == 1000 and status["summary"]["fills"] == 0
    assert status["summary"]["attempts"] == 1


def test_pre_submission_skip_and_invalid_campaign(case):
    observer, writer, clock, ex = case
    add(writer, "stale")
    clock[0] += 10
    add(writer, "foreign", clock[0], "different")
    add(writer, "expensive", clock[0])
    ex.ask = .92
    observer.step()
    assert observer.summary()["skipped"] == 1
    clock[0] += 3.1
    observer.step()
    assert observer.summary()["skipped"] == 2 and observer.summary()["missing"] == 1
    assert observer.summary()["attempts"] == 0
    with pytest.raises(ValueError):
        Observer(observer.db, observer.source, {**RUN, "config_id":"different"}, ex)
    with pytest.raises(sqlite3.OperationalError):
        observer.source.execute("DELETE FROM kelly_probability_observations")


def test_entry_rechecks_at_original_cap_and_only_before_expiry(case):
    observer, writer, clock, ex = case
    add(writer)
    ex.ask = .90
    observer.step()
    clock[0] += .1
    observer.step()
    assert len(ex.calls) == 1
    # A newly received adverse price is recorded, without submitting.
    clock[0] += .3
    ex.ask = .83
    observer.step()
    row = observer.snapshot()["recent"][0]
    assert (row["state"], row["checks"], row["first_ask"], row["last_ask"]) == ("SEEN", 2, .90, .83)
    cap = row["price_cap"]
    clock[0] = START + 2.95
    ex.ask = cap
    observer.step()
    assert observer.summary()["pending"] == 1
    clock[0] += 1.1
    observer.step()
    assert observer.summary()["fills"] == observer.summary()["attempts"] == 1
    assert observer.snapshot()["recent"][0]["price"] == pytest.approx(cap, abs=1e-6)

    add(writer, "too-late", at=clock[0])
    ex.ask = .90
    observer.step()
    clock[0] += 3.01
    ex.ask = .50
    observer.step()
    last = observer.snapshot()["recent"][0]
    assert last["state"] == "SKIPPED" and "90¢" in last["reason"] and last["submitted"] is None
    assert observer.summary()["attempts"] == 1


def test_zero_fill_retry_requires_new_quote_own_arrival_and_budget(case):
    observer, writer, clock, ex = case
    add(writer)
    observer.step()
    clock[0] += 1.1
    ex.ask = .90
    observer.step()
    assert observer.summary()["pending"] == 0 and observer.summary()["unfilled"] == 1
    assert observer.snapshot()["recent"][0]["state"] == "RECHECK"
    recovered = Observer(observer.db, observer.source, RUN, ex, lambda:clock[0])
    clock[0] += .3
    ex.ask, ex.receipt_lag = .62, .4
    recovered.step()
    assert recovered.summary()["attempts"] == 1
    ex.receipt_lag = 0
    clock[0] += .3
    recovered.step()
    assert recovered.summary()["pending"] == recovered.summary()["reorders"] == 1
    assert recovered.summary()["available"] == 990
    clock[0] += .9
    recovered.step()
    assert recovered.summary()["fills"] == 0
    ex.size = 3
    clock[0] += .2
    recovered.step()
    recovered.step()
    s = recovered.summary()
    assert (s["signals"], s["attempts"], s["unfilled"], s["fills"]) == (1, 2, 1, 1)
    assert s["available"] == pytest.approx(1000 - s["open_cost"])
    a, b = recovered.db.execute("SELECT * FROM observer_orders ORDER BY number").fetchall()
    assert json.loads(a["fill"])["shares"] == 0 and json.loads(b["fill"])["shares"] == 1.5
    assert json.loads(b["terms"])["limit"] == json.loads(a["terms"])["limit"]
    assert b["submitted"] > json.loads(a["arrival_book"])["received_ms"]/1000
    assert json.loads(b["arrival_book"])["received_ms"]/1000 >= b["due"] == b["submitted"] + 1


def test_delayed_fetch_cannot_submit_or_reuse_old_signal(case):
    observer, writer, clock, ex = case
    add(writer)
    entry = ex.entry

    def slow(*args):
        info, book = entry(*args)
        clock[0] += 3.1
        return info, book

    ex.entry = slow
    observer.step()
    row = observer.snapshot()["recent"][0]
    assert row["state"] == "SKIPPED" and "3.10 秒" in row["reason"]
    assert observer.summary()["available"] == 1000


def test_two_confirmed_empty_orders_end_the_market_even_if_price_recovers(case):
    observer, writer, clock, ex = case
    add(writer)
    for elapsed, ask in ((0, .61), (1.01, .93), (1.24, .62), (2.25, .93), (2.6, .61)):
        clock[0], ex.ask = START + elapsed, ask
        observer.step()
    assert observer.snapshot()["recent"][0]["state"] == "UNFILLED"
    s = observer.summary()
    assert (s["attempts"], s["unfilled"], s["fills"], s["available"]) == (2, 2, 0, 1000)
    assert observer.db.execute("SELECT count(arrival_book) FROM observer_orders").fetchone()[0] == 2


def test_recovery_without_verified_depth_or_fee_never_creates_a_fill(case):
    observer, writer, clock, ex = case
    add(writer)
    ex.age = 4
    observer.step()
    clock[0] += 3.01
    observer.step()
    assert observer.snapshot()["recent"][0]["state"] == "NO_EVIDENCE"
    add(writer, "changed-fee", clock[0])
    ex.age, ex.rate = 0, .05
    observer.step()
    assert observer.summary()["missing"] == 2 and observer.summary()["attempts"] == 0


def test_historical_zero_keeps_original_ledger_and_displays_known_prices(case):
    observer, writer, clock, ex = case
    add(writer)
    observer.step()
    # Schema after upgrade of a pre-existing V1 pending order: no V2 watch or attempts.
    with observer.db:
        observer.db.execute("DELETE FROM quote_watch")
        observer.db.execute("DELETE FROM observer_orders")
    clock[0] += 1.29
    ex.ask = .90
    observer.step()
    before = tuple(observer.db.execute("SELECT * FROM observations").fetchone())
    clock[0] += .3
    ex.ask = .55
    reopened = Observer(observer.db, observer.source, RUN, ex, lambda:clock[0])
    reopened.step()
    row = reopened.snapshot()["recent"][0]
    assert row["checks"] is None and row["state"] == "UNFILLED" and "1.29 秒" in row["reason"]
    assert "90¢" in row["reason"] and reopened.summary()["attempts"] == 1
    assert before == tuple(observer.db.execute("SELECT * FROM observations").fetchone())


def test_prepared_quotes_identity_freshness_parallel_fallback_and_independent_arrival(case):
    _, _, clock, ex = case
    market = MarketRound("r", "BTC", START-30, START+270, 60000,
                         condition_id="C", up_token="U", down_token="D")
    book = {**ex.rest_book("U"), "source": "clob-ws-live"}
    feed = SimpleNamespace(market=market, rules_checked_at=START, current=lambda: market,
                           lock=threading.Lock(), quotes={"Up": book}, rules={"Up": {
                               "token_id": "U", "tick_size": "0.01", "min_order_size": 5}})
    exchange = Mock(wraps=ex)
    exchange.market_info.side_effect = lambda m, force=False: ex.market_info(m)
    with ThreadPoolExecutor(max_workers=2) as pool:
        quotes = ObserverQuotes(exchange, feed, pool, lambda:clock[0])
        quotes.maintain()
        quotes.warming.result(timeout=2)
        _, hot = quotes.entry(market, "Up", "U")
        assert hot["source"] == "clob-ws-live" and quotes.status()["terms_ready"]
        assert exchange.rest_book.call_count == 0 and exchange.market_info.call_count == 1
        assert quotes.cached_book(replace(market, condition_id="other"), "Up", "U") is None
        clock[0] += 1
        assert quotes.cached_book(market, "Up", "U") is None
        ex.ask = .91
        assert quotes.rest_book("U")["best_ask"] == .91
        clock[0] += 5
        assert not quotes.status()["terms_ready"]
        # Both cold lookups must be in flight together; a serial implementation times out.
        together = threading.Barrier(2)
        def metadata(market):
            together.wait(timeout=2)
            return ex.market_info(market)
        def depth(token):
            together.wait(timeout=2)
            return ex.rest_book(token)
        exchange.market_info.side_effect, exchange.rest_book.side_effect = metadata, depth
        _, cold = quotes.entry(market, "Up", "U")
        assert cold["best_ask"] == .91


@pytest.mark.parametrize("issue", [None, "wrong-condition", "wrong-token", "future-version", "size-change"])
def test_public_v2_book_from_entry_through_independent_arrival(case, monkeypatch, issue):
    observer, writer, clock, fixture = case
    monkeypatch.setattr(time, "time", lambda:clock[0])
    rest = object.__new__(KellyPublicExchange)
    rest._reader = Mock()
    rest._reader.settings.clob_url = "https://public.test"
    rest.market_info = fixture.market_info
    wire = {"asset_id": "U", "market": "C", "version": "v2", "min_order_size": "5", "tick_size": "0.01",
            "bids": [{"size":"100", "price":"0.60"}], "asks": [{"size":"100", "price":"0.61"}]}
    def get_book(url, *, params):
        assert url == "https://public.test/book" and params == {"token_id":"U"}
        response = Mock()
        response.json.return_value = {**wire, "timestamp":str(clock[0]*1000)}
        return response
    rest._reader.http.get.side_effect = get_book
    feed = SimpleNamespace(lock=threading.Lock(), market=None)
    with ThreadPoolExecutor(max_workers=2) as pool:
        observer.exchange = ObserverQuotes(rest, feed, pool, lambda:clock[0])
        add(writer)
        observer.step()
        assert observer.summary()["pending"] == 1
        # Use a second, independently fetched book at arrival; a changed rule or identity cannot fill.
        clock[0] += 1.15
        if issue == "wrong-condition":
            wire["market"] = "other"
        elif issue == "wrong-token":
            wire["asset_id"] = "D"
        elif issue == "future-version":
            wire["version"] = "unsupported"
        elif issue == "size-change":
            wire["min_order_size"] = "20"
        wire["bids"][0]["price"] = "0.57"
        wire["asks"][0]["price"] = "0.58"
        observer.step()
        assert rest._reader.http.get.call_count == 2
        clock[0] += 3
        observer.step()
        row = observer.db.execute("SELECT * FROM observations").fetchone()
        if issue:
            assert row["state"] == "NO_EVIDENCE" and row["quantity"] == 0
            assert "模拟盘口" in row["reason"]
        else:
            assert row["state"] == "OPEN" and row["quantity"] > 0
            assert json.loads(row["submission_book"])["best_ask"] == .61
            arrival = json.loads(row["arrival_book"])
            assert arrival["best_ask"] == .58 and arrival["condition_id"] == "C"
            assert arrival["received_ms"] >= row["due"]*1000


def test_public_status_route_reads_atomic_ledger_and_flags_staleness(case, tmp_path, monkeypatch):
    observer, *_ = case
    folder = tmp_path / "kelly-observer-public"
    folder.mkdir()
    handler = object.__new__(Handler)
    handler.server = Mock()
    handler.server.bot.settings.db_path = tmp_path / "dashboard.db"
    handler._send_json = Mock()
    handler._send_error_json = Mock()
    handler._kelly_observer_snapshot(False)
    handler._send_error_json.assert_called_once_with(HTTPStatus.SERVICE_UNAVAILABLE, "暂时读不到信号观察组", False)
    publish(folder, observer.snapshot())
    for age, stale in [(1,False), (16,True)]:
        monkeypatch.setattr("polybot2other.web.time.time", lambda: START+age)
        handler._kelly_observer_snapshot()
        assert handler._send_json.call_args.args[0]["stale"] is stale
    publish(folder, {**observer.snapshot(), "mode":"LIVE"})
    handler._kelly_observer_snapshot()
    assert handler._send_error_json.call_count == 2


def test_shared_limit_changes_only_new_observations_and_reserves_each_order(case, tmp_path):
    observer, writer, clock, ex = case
    settings = tmp_path / "settings.json"
    observer.settings_path = settings
    settings.write_text('{"limit_usd":5}')
    add(writer, "legacy")
    observer.step()
    assert observer.summary()["reserved"] == 5
    settings.write_text('{"limit_usd":14.25}')
    clock[0] += .2
    add(writer, "new", clock[0])
    observer.step()
    snap = observer.snapshot()
    assert snap["stake"] == snap["settings"]["limit_usd"] == 14.25
    assert {r["round_id"]:r["limit_usd"] for r in snap["recent"]} == {"legacy":5,"new":14.25}
    assert snap["summary"]["reserved"] == 19.25
    assert snap["summary"]["available"] == 980.75
    # After restart and a bad settings file, the prior good configuration still applies.
    settings.write_text('{"limit_usd":1000}')
    resumed = Observer(observer.db, observer.source, RUN, ex, lambda:clock[0], settings_path=settings)
    resumed.step()
    assert resumed.snapshot()["stake"] == 14.25
    assert resumed.summary()["reserved"] == 19.25 and "额度" in resumed.snapshot()["error"]
    clock[0] += 1.2
    resumed.step()
    s = resumed.summary()
    assert s["fills"] == 2 and s["reserved"] == 0
    assert 18 < s["open_cost"] <= 19.25


def test_recheck_uses_original_submitted_amount_after_setting_changes(case):
    observer, writer, clock, ex = case
    observer.set_paper_limit(5)
    add(writer)
    observer.step()
    observer.set_paper_limit(25)
    clock[0] += 1.1
    ex.ask = .9
    observer.step()
    assert observer.summary()["reserved"] == 0
    clock[0] += .3
    ex.ask = .62
    observer.step()
    orders = observer.db.execute("SELECT terms FROM observer_orders ORDER BY number").fetchall()
    assert [json.loads(r[0])["amount"] for r in orders] == [5,5]
    assert observer.summary()["reserved"] == 5
    clock[0] += 1.1
    observer.step()
    assert 0 < observer.summary()["open_cost"] <= 5
    assert observer.summary()["reserved"] == 0
    assert observer.snapshot()["stake"] == 25


def test_upgrade_legacy_seen_and_pending_keep_five_dollar_budget(case):
    observer, writer, clock, ex = case
    observer.set_paper_limit(5)
    add(writer, "pending")
    observer.step()
    add(writer, "seen")
    observer.capture()
    with observer.db:
        # The old schema had observations and orders, but no configurable budget tables.
        observer.db.execute("DROP TABLE observer_budgets")
        observer.db.execute("DROP TABLE observer_settings")
    resumed = Observer(observer.db, observer.source, RUN, ex, lambda:clock[0])
    assert resumed.snapshot()["stake"] == 10
    assert {r["limit_usd"] for r in resumed.snapshot()["recent"]} == {5}
    assert resumed.summary()["reserved"] == 5
    resumed.step()
    assert resumed.summary()["reserved"] == 10


def seed_price_control_history(writer, n=112):
    for i in range(n):
        decision = START - (n-i)*3600
        outcome = "Up" if i % 4 else "Down"
        writer.execute("""INSERT INTO kelly_probability_observations
            VALUES(?,?,?,'Up','s','MAIN','{}',?,?,'Gamma:outcomePrices',.62,.85,?)""",
            (f"prior-{i}",decision,decision+200,outcome,decision+215,decision))
    writer.commit()


def test_calibrated_limit_cutoff_replay_and_accounting(case):
    from polybot2other.kelly_price_control import evaluate
    ob, writer, clock, ex = case
    seed_price_control_history(writer)
    samples = ob.control.samples(START)
    before = evaluate(samples, START, .82, .62)
    # A past decision whose label arrives at, or after, this decision cannot change its forecast.
    augmented = list(samples) + [(START-400, START, .62,.85, False), (START-100, START+200, .62,.85, False)]
    assert evaluate(augmented, START, .82, .62) == before
    assert before["ready"] and before["n"] == 112 and before["validation_n"] == 52
    assert before["brier"] < before["raw_brier"] and before["lower"] < before["p"] < .82
    assert ob.control.snapshot()["summary"]["signals"] == 0
    ob.set_paper_limit(7)
    ex.ask = .54
    add(writer)
    ob.step()
    ctl = ob.control.snapshot()
    assert ctl["summary"]["pending"] == 1 and ctl["summary"]["available"] == 993
    ob.set_paper_limit(20)
    clock[0] += 1.2
    ex.size = 4
    resumed = Observer(ob.db, ob.source, RUN, ex, lambda:clock[0])
    resumed.step()
    ctl = resumed.control.snapshot()
    assert ctl["recent"][0]["qty"] == 2
    assert 1.08 < ctl["recent"][0]["cost"] <= 7
    assert ctl["summary"]["pending"] == 0 and ctl["summary"]["fills"] == 1
    clock[0] = START + 220
    with writer:
        writer.execute("""UPDATE kelly_probability_observations SET outcome='Up',
            label_observed_at=?, label_source='Gamma:outcomePrices'""", (clock[0],))
    resumed.step()
    resumed.step()
    ctl = resumed.control.snapshot()
    assert ctl["summary"]["settled"] == 1 and ctl["paired_baseline"]["settled"] == 1
    profit = 2 - ctl["recent"][0]["cost"]
    assert ctl["summary"]["pnl"] == pytest.approx(profit)
    assert ctl["summary"]["available"] == pytest.approx(1000+profit)


@pytest.mark.parametrize("price,expected", [(.73,"SKIP"),(.54,"UNFILLED")])
def test_calibrated_control_stricter_than_baseline(case, price, expected):
    ob, writer, clock, ex = case
    seed_price_control_history(writer)
    add(writer)
    ex.ask = price
    ob.step()
    clock[0] += 1.2
    ex.ask = .73
    ob.step()
    ctl = ob.control.snapshot()
    assert ctl["recent"][0]["state"] == expected and ctl["summary"]["available"] == 1000
    assert ob.summary()["positions"] == 1


def test_calibrated_control_insufficient_and_lost_arrival(case):
    ob, writer, clock, ex = case
    add(writer)
    ob.step()
    assert ob.control.snapshot()["recent"][0]["state"] == "SKIP"
    assert ob.control.snapshot()["calibration"]["n"] == 0
    seed_price_control_history(writer)
    clock[0] += 4
    ex.ask = .54
    add(writer, "r2", clock[0])
    ob.step()
    assert ob.control.snapshot()["summary"]["pending"] == 1
    clock[0] += 10
    ob.step()
    ctl = ob.control.snapshot()
    assert ctl["recent"][0]["state"] == "NO_EVIDENCE"
    assert ctl["summary"]["attempts"] == 1 and ctl["summary"]["available"] == 1000
