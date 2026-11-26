import json
import sqlite3
from contextlib import closing
from http import HTTPStatus
from unittest.mock import Mock

import pytest

from polybot2other.paper_kelly_observer import IDENTITY, SOURCE, Observer, encode, publish, source_connection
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

    def rest_book(self, token):
        self.calls.append((self.clock[0], token))
        return {"token_id": token, "tick_size": "0.01", "min_order_size": 5, "best_ask": self.ask,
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
                outcome TEXT,label_observed_at REAL,label_source TEXT);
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
        writer.execute("INSERT INTO kelly_probability_observations VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL)",
                       (round_id, at, market["ends_at"], side, "snapshot-"+round_id, "MAIN", encode(record)))


@pytest.mark.parametrize("won,partial", [(True,False),(False,False),(True,True)])
def test_forward_execution_fee_settlement_restart(case, won, partial):
    observer, writer, clock, exchange = case
    add(writer, "old", START-1)
    add(writer)
    observer.step()
    assert observer.summary()["signals"] == observer.summary()["attempts"] == 1
    assert observer.summary()["available"] == 995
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
    assert row["state"] == "OPEN" and row["cost"] <= 5_000_000 and row["fees"] > 0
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
    assert observer.summary()["skipped"] == 2 and observer.summary()["missing"] == 1
    assert observer.summary()["attempts"] == 0
    with pytest.raises(ValueError):
        Observer(observer.db, observer.source, {**RUN, "config_id":"different"}, ex)
    with pytest.raises(sqlite3.OperationalError):
        observer.source.execute("DELETE FROM kelly_probability_observations")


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
    handler._send_error_json.assert_called_once_with(HTTPStatus.SERVICE_UNAVAILABLE, "暂时读不到 $5 观察组", False)
    publish(folder, observer.snapshot())
    for age, stale in [(1,False), (16,True)]:
        monkeypatch.setattr("polybot2other.web.time.time", lambda: START+age)
        handler._kelly_observer_snapshot()
        assert handler._send_json.call_args.args[0]["stale"] is stale
    publish(folder, {**observer.snapshot(), "mode":"LIVE"})
    handler._kelly_observer_snapshot()
    assert handler._send_error_json.call_count == 2
