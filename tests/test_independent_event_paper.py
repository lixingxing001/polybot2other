import sqlite3
import time

import pytest

from polybot2other.independent_event_ledger import EventLedger
from polybot2other.independent_event_paper import EventWorker

NOW = 1_790_000_000_000


def market(i=0, event="group"):
    return {
        "condition": f"condition-{i}",
        "slug": f"market-{i}",
        "tokens": [f"yes-{i}", f"no-{i}"],
        "event": event,
        "outcomes": ["Yes", "No"],
        "end": NOW // 1000 + 3600,
        "category": "Politics",
        "title": f"Event {i}",
    }


def book(now=NOW):
    return {
        "asks": [[0.90, 5], [0.91, 30]],
        "bids": [[0.88, 30]],
        "source_ms": now - 200,
        "requested_ms": now - 70,
        "received_ms": now - 10,
        "min_size": 5,
        "tick": 0.01,
        "fee_rate": 0.02,
        "fee_exponent": 1,
    }


def model(effective, quote):
    assert quote <= effective
    return {
        "n": 90,
        "wins": 86,
        "weeks": 7,
        "allowed": True,
        "p_estimate": 0.963,
        "p_lower": 0.946,
        "price_band": "0.90–0.95",
        "horizon_band": "0–1 d",
    }


def buy(ledger, m=None, b=None, now=NOW, cycle=1, estimate=model):
    m = m or market()
    return ledger.consider(
        m, m["tokens"][0], b if b is not None else book(now), now, cycle, estimate
    )


def test_entry_fees_order_depth_and_official_result(tmp_path):
    l = EventLedger(tmp_path / "paper.db", NOW)
    r = buy(l)
    assert r["decision"] == "BUY" and 9.97 < r["cost"] <= 10 and r["fee"] > 0
    assert r["effective_price"] > r["quote_price"] > 0.9
    assert (
        r["n"] == 90
        and r["p_lower"] == 0.946
        and r["edge"] == pytest.approx(0.946 - r["effective_price"])
    )
    l.close()
    l = EventLedger(tmp_path / "paper.db", NOW + 10_000)
    m = market()
    assert buy(l) == r
    assert buy(l, cycle=2)["decision"] == "SKIP"
    assert l.consider(m, m["tokens"][1], book(), NOW, 3, model)["decision"] == "SKIP"
    snap = l.snapshot(NOW)
    assert snap["counts"] == {"decisions": 3, "buys": 1, "skips": 2}
    assert snap["accounts"][0]["cash"] == pytest.approx(100 - r["cost"])
    assert snap["positions"][0]["value"] < r["shares"] * 0.88
    assert l.snapshot(NOW + 50_000)["accounts"][0]["nav"] is None
    assert l.holdings() == [m]
    with pytest.raises(ValueError):
        l.settle(m, {m["tokens"][0]: 0.99, m["tokens"][1]: 0.01}, NOW + 1000)
    assert l.settle(m, dict(zip(m["tokens"], [1, 0])), NOW + 1000)
    assert not l.settle(m, dict(zip(m["tokens"], [1, 0])), NOW + 1500)
    snap = l.snapshot(NOW + 2000)
    assert snap["accounts"][0]["cash"] == pytest.approx(100 - r["cost"] + r["shares"])
    assert snap["accounts"][0]["realized"] == pytest.approx(r["shares"] - r["cost"])
    assert "net_pnl" in snap["settlements"][0] and not l.holdings()
    assert buy(l, cycle=4)["decision"] == "SKIP"
    l.close()


@pytest.mark.parametrize(
    "patch",
    [
        {"source_ms": NOW - 32_000},
        {"received_ms": NOW - 4000, "source_ms": NOW - 6000},
        {"bids": [[0.90, 40]]},
        {"min_size": 100},
        {"asks": []},
        {"fee_rate": "nan"},
        {"asks": [[0.90, -2]]},
        {"asks": [[0.90, 4], [0.90, 5]]},
        {"asks": [[0.899, 100]]},
        {"asks": [[0.90, 1.5]]},
    ],
)
def test_ineligible_books_never_spend(tmp_path, patch):
    l = EventLedger(tmp_path / "test.db", NOW)
    assert buy(l, b={**book(), **patch})["decision"] == "SKIP"
    assert l.snapshot(NOW)["accounts"][0]["cash"] == 100
    l.close()


def test_caps_fees_per_event_global_and_no_cash_loss_at_void(tmp_path):
    l = EventLedger(tmp_path / "test.db", NOW)
    records = [buy(l, market(i, str(i // 3))) for i in range(14)]
    assert all(r["decision"] == "SKIP" for i, r in enumerate(records) if i % 3 == 2)
    held = l.snapshot(NOW)["positions"]
    assert 79 < sum(p["cost"] for p in held) <= 80
    for g in {p["event"] for p in held}:
        assert sum(p["cost"] for p in held if p["event"] == g) <= 20
    assert l.settle(market(0, "0"), {"yes-0": 0.5, "no-0": 0.5}, NOW + 5000)
    assert buy(l, market(100, "new"), now=NOW + 6000)["decision"] == "BUY"
    assert l.snapshot(NOW + 6000)["accounts"][0]["settled_drawdown"] > 0
    l.close()


def test_calibration_uncertainty_and_effective_cost_are_binding(tmp_path):
    l = EventLedger(tmp_path / "test.db", NOW)
    for i, change in enumerate(
        [
            {"allowed": False, "reason": "样本不足"},
            {"p_lower": 0.902},
            {"p_lower": float("nan")},
            {"n": 0},
            {"wins": 91},
        ]
    ):

        def evaluate(effective, quote, change=change):
            return {**model(effective, quote), **change}

        r = buy(l, market(i), estimate=evaluate)
        assert r["decision"] == "SKIP"
    assert not l.holdings()
    l.close()


def test_worker_scans_without_wallet_and_records_a_decision(tmp_path):
    m = market()
    calls = []

    class Feed:
        def discover(self, now):
            calls.append("discover")
            return [m]

        def refresh_history(self, now):
            return [1, 2, 3]

        def book(self, market, token):
            calls.append(("book", token))
            return book()

        def evaluate(self, market, token, price, now, samples, *, quote_price):
            calls.append(("model", token))
            return model(price, quote_price)

        def resolution(self, market):
            return dict(zip(m["tokens"], [0, 1]))

    l = EventLedger(tmp_path / "test.db", NOW)
    w = EventWorker(l, Feed(), clock=lambda: NOW)
    try:
        until = time.monotonic() + 2
        while time.monotonic() < until and not w.snapshot()["settlements"]:
            w.step()
            time.sleep(0.002)
        s = w.snapshot()
        assert set(s["counts"]) == {"buys", "skips", "decisions"}
        assert s["health"]["market_count"] == 1 and s["health"]["sample_count"] == 3
        assert s["health"]["scan_ms"] == NOW and s["health"]["history_ms"] == NOW
        assert (
            s["settlements"]
            and s["mode"] == "PAPER_ONLY"
            and s["strategy_id"] == "EVENT_VALUE_PAPER_V2"
        )
        assert len(s["accounts"]) == 1 and s["accounts"][0]["id"] == "event"
        assert "discover" in calls and ("book", m["tokens"][0]) in calls
    finally:
        w.close()
        l.close()


def test_foreign_ledger_refused(tmp_path):
    p = tmp_path / "other.db"
    with sqlite3.connect(p) as c:
        c.execute("CREATE TABLE existing_wallet(cash)")
    with pytest.raises(ValueError, match="独立"):
        EventLedger(p)


def test_cold_scan_publishes_heartbeat_while_public_sources_are_slow(tmp_path):
    import json
    from threading import Event

    from polybot2other.independent_event_paper import publish

    gate = Event()

    class Feed:
        def discover(self, now):
            gate.wait(2)
            return []

        def refresh_history(self, now):
            gate.wait(2)
            return []

        def book(self, *args):
            raise AssertionError("No discovered markets")

        def resolution(self, *args):
            raise AssertionError("No holdings")

    ledger = EventLedger(tmp_path / "state.db", NOW)
    worker = EventWorker(ledger, Feed(), clock=lambda: NOW)
    try:
        worker.step()
        publish(tmp_path / "status.json", worker.snapshot())
        status = json.loads((tmp_path / "status.json").read_text())
        assert status["health"]["heartbeat_ms"] == NOW
        assert status["health"]["discovery_ms"] is None
        assert status["health"]["history_ms"] is None
        assert status["health"]["in_progress"]["history"] == 1
        assert status["accounts"][0]["nav"] == 100
    finally:
        gate.set()
        worker.close()
        ledger.close()
