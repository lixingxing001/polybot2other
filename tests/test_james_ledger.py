from contextlib import closing

import pytest

from polybot2other.james_ledger import JamesLedger

T = 1_800_000_000_000
M = {
    "slug": "will-a-win",
    "condition": "cx",
    "event": "e",
    "end": T // 1000 + 300,
    "tokens": ["a", "b"],
    "outcomes": ["Home", "Away"],
    "title": "A or B?",
}


@pytest.fixture
def ledger(tmp_path):
    with closing(JamesLedger(tmp_path / "james.sqlite", start_ms=T)) as obj:
        yield obj


def trade(key, ms, *, m=M, side="BUY", px=0.98, qty=200, token=None, delay=0):
    return {
        "key": key,
        "at_ms": ms,
        "observed_ms": ms + delay,
        "slug": m["slug"],
        "condition": m["condition"],
        "token": token or m["tokens"][0],
        "side": side,
        "price": px,
        "size": qty,
    }


def books(ms, *, token="a", bid=0.96, ask=0.98, depth=100, minimum=5, rate=0.05):
    return {
        token: {
            "bids": [(bid, depth)],
            "asks": [(ask, depth)],
            "source_ms": ms,
            "requested_ms": ms,
            "received_ms": ms,
            "min_size": minimum,
            "tick": 0.001,
            "fee_rate": rate,
        }
    }


def accounts(o, ms):
    return {a["id"]: a for a in o.snapshot(ms)["accounts"]}


def enter(o, ms, *, m=M, px=0.98):
    signal = trade("buy" + m["slug"], ms, m=m, px=px)
    o.observe([signal], ms)
    o.process(m, books(ms + 100, token=m["tokens"][0], bid=px - 0.02, ask=px), ms + 100)


def test_common_execution_after_observation_fees_and_hold_to_official(ledger):
    ms = T + 200
    t = trade("buy", ms, delay=150)
    ledger.observe([t, t], ms + 150)
    assert ledger.jobs(ms + 150) == [
        {"slug": M["slug"], "condition": "cx", "tokens": ["a"]}
    ]
    b = books(ms + 250)
    b["a"]["requested_ms"] = ms + 120
    ledger.process(M, b, ms + 250)
    assert accounts(ledger, ms + 250)["exit"]["cash"] == 100
    b["a"]["requested_ms"] = ms + 200
    ledger.process(M, b, ms + 250)
    s = ledger.snapshot(ms + 250)
    assert (
        len(s["positions"]) == 2
        and s["positions"][0]["shares"] == s["positions"][1]["shares"]
    )
    assert all(a["fees"] > 0 and 90 <= a["cash"] < 90.02 for a in s["accounts"])
    assert s["positions"][0]["mark_ms"] == ms + 250
    assert (
        s["comparisons"][0]["status"] == "OPEN"
        and s["comparisons"][0]["hold_pnl"] is None
    )
    assert ledger.unsettled() == [M]
    assert all(
        a["equity"] is None and a["missing_marks"] == 1
        for a in ledger.snapshot(ms + 5000)["accounts"]
    )
    with pytest.raises(ValueError):
        ledger.settle(M["slug"], {"a": 0.7, "b": 0.3}, ms + 5001)
    assert ledger.unsettled() == [M]
    assert ledger.settle(M["slug"], {"a": 1, "b": 0}, ms + 5001)
    assert not ledger.settle(M["slug"], {"a": 1, "b": 0}, ms + 5002)
    s = ledger.snapshot(ms + 5002)
    assert s["comparisons"][0]["status"] == "CLOSED"
    assert s["comparisons"][0]["hold_pnl"] == s["comparisons"][0]["exit_pnl"] > 0
    assert all(a["realized"] == a["settled_pnl"] for a in s["accounts"])
    assert [x["settled_events"] for x in s["bands"] if x["band"] == "97_100"] == [1, 1]


def test_partial_sale_depth_dedup_expiry_and_settlement(ledger):
    enter(ledger, T + 5)
    ms = T + 2000
    t = trade("sell", ms, side="SELL", px=0.93)
    ledger.observe([t], ms)
    b = books(ms + 4, bid=0.92, ask=0.94, depth=3)
    ledger.process(M, b, ms + 4)
    ledger.observe([t], ms + 5)
    ledger.process(M, books(ms + 50, bid=0.92, ask=0.94, depth=3), ms + 50)
    s = ledger.snapshot(ms + 50)
    sells = [r for r in s["recent"] if r["action"] == "SELL"]
    assert len(sells) == 1 and sells[0]["shares"] == 3 and sells[0]["fee"] > 0
    assert (
        accounts(ledger, ms + 50)["exit"]["cash"]
        > accounts(ledger, ms + 50)["hold"]["cash"]
    )
    ledger.observe([], ms + 31000)
    assert (
        next(p for p in ledger.snapshot(ms + 31000)["positions"] if p["arm"] == "exit")[
            "exit_state"
        ]
        == "SKIP"
    )
    ledger.observe([trade("later", ms + 32000, side="SELL")], ms + 32000)
    ledger.process(M, books(ms + 32010, bid=0.95, ask=0.96), ms + 32010)
    assert (
        sum(r["action"] == "SELL" for r in ledger.snapshot(ms + 32010)["recent"]) == 1
    )
    ledger.settle(M["slug"], {"a": 0, "b": 1}, ms + 40000)
    a = accounts(ledger, ms + 40000)
    assert a["hold"]["settled_pnl"] < a["exit"]["settled_pnl"] < 0
    assert a["exit"]["settled_drawdown"] == pytest.approx(-a["exit"]["settled_pnl"])
    assert a["hold"]["losses"] == a["exit"]["losses"] == 1


def test_all_out_on_first_sale_versus_official_void(ledger):
    enter(ledger, T + 10, px=0.95)
    ms = T + 2500
    ledger.observe(
        [
            trade("wrong-token", ms - 1, side="SELL", token="b"),
            trade("sell", ms, side="SELL", px=0.96),
        ],
        ms,
    )
    ledger.process(M, books(ms + 10, bid=0.96, ask=0.98), ms + 10)
    s = ledger.snapshot(ms + 10)
    assert len(s["positions"]) == 1 and s["positions"][0]["arm"] == "hold"
    assert (
        s["comparisons"][0]["status"] == "PARTIAL"
        and s["comparisons"][0]["exit_pnl"] is not None
    )
    assert s["settlements"][0]["closed_by"] == "WALLET_SELL"
    ledger.settle(M["slug"], {"a": 0.5, "b": 0.5}, ms + 1000)
    s = ledger.snapshot(ms + 1000)
    assert len(s["settlements"]) == 2
    assert [r["settled_events"] for r in s["bands"] if r["band"] == "80_97"] == [1, 1]
    assert s["comparisons"][0]["hold_pnl"] < 0


@pytest.mark.parametrize(
    ("source", "quote", "fee"),
    [(0.984, 0.99, 0), (0.9999, 0.9999, 1), (0.97, 0.974, 0.1)],
)
def test_hard_all_in_price_tolerance_and_positive_payout(ledger, source, quote, fee):
    ms = T + 100
    ledger.observe([trade("t", ms, px=source)], ms)
    # If taker fees fail the hard cap, a nominally cheap displayed ask is insufficient.
    ledger.process(M, books(ms + 1, bid=quote - 0.01, ask=quote, rate=fee), ms + 1)
    assert not ledger.snapshot(ms + 1)["positions"]


def test_scope_floor_and_newer_leader_sale_before_paper_entry(ledger):
    ms = T + 500
    ledger.observe(
        [
            trade("early", T - 500),
            trade("low", ms - 1, px=0.79),
            trade("open", ms, px=0.95),
            trade("gone", ms, side="SELL", px=0.94),
        ],
        ms,
    )
    ledger.process(M, books(ms + 5, bid=0.92, ask=0.95), ms + 5)
    s = ledger.snapshot(ms + 5)
    assert not s["positions"] and not s["pending"]
    assert s["accounts"][0]["outside_sample"] == 1 and s["accounts"][0]["signals"] == 1
    assert all(r["key"] != "early" for r in s["recent"])


def test_restart_rejects_old_signals_preserves_cash_and_ledger(tmp_path):
    path = tmp_path / "db"
    with closing(JamesLedger(path, start_ms=T)) as j:
        j.observe([trade("before", T + 1)], T + 1)
    with closing(JamesLedger(path, start_ms=T + 1000)) as j:
        j.observe([trade("ignored", T + 10)], T + 1010)
        assert not j.jobs(T + 1010)
        enter(j, T + 1100)
        assert j.snapshot(T + 1200)["started_ms"] == T
    with closing(JamesLedger(path, start_ms=T + 2000)) as j:
        j.observe([trade("another", T + 2100)], T + 2100)
        assert accounts(j, T + 2100)["hold"]["events"] == 1
        assert sum(x["action"] == "BUY" for x in j.snapshot(T + 2100)["recent"]) == 2


def test_correlated_and_total_budget_are_shared_admission_limits(ledger):
    ms = T + 10
    for k in range(10):
        event = "first" if k < 3 else str(k)
        m = {**M, "slug": "s" + str(k), "condition": "c" + str(k), "event": event}
        enter(ledger, ms + k * 150, m=m)
    s = ledger.snapshot(ms + 1500)
    assert all(a["events"] == 8 and 79.8 < a["exposure"] <= 80 for a in s["accounts"])
    assert all(a["cash"] >= 20 for a in s["accounts"])
    assert all(r["cost"] <= 20 for r in s["concentration"])
    assert len([r for r in s["recent"] if r["action"] == "SKIP"]) == 2


def test_end_or_minimum_size_prevents_synthetic_orders(ledger):
    ms = T + 10
    ledger.observe([trade("thin", ms)], ms)
    ledger.process(M, books(ms + 1, depth=2), ms + 1)
    assert not ledger.snapshot(ms + 1)["positions"]
    ms = M["end"] * 1000 + 10
    ledger.observe([trade("late", ms)], ms)
    ledger.process(M, books(ms + 1), ms + 1)
    assert not ledger.snapshot(ms + 1)["positions"]


def test_skipped_signal_keeps_wallet_labels_before_any_market_lookup(ledger):
    t = {
        **trade("low", T + 50, px=0.35),
        "title": "Named market",
        "event_slug": "named-event",
        "outcome": "No",
    }
    ledger.observe([t], T + 50)
    [record] = ledger.snapshot(T + 50)["recent"]
    assert (record["title"], record["event"], record["side"], record["action"]) == (
        "Named market",
        "named-event",
        "No",
        "SKIP",
    )
