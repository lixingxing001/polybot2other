from datetime import date
from decimal import Decimal

import pytest

from polybot2other.tail_ledger import TailLedger
from polybot2other.tail_market import (
    DECISION_WINDOW,
    INDEX_GRACE,
    ORDER_LIFE,
    SCALE,
    PublicFeed,
    close_history,
    next_period,
    parse_book,
    period,
    select_candidate,
)
from polybot2other.tail_paper import TailRunner

M = {"token": "2", "condition": "0xabc", "slug": "daily-no", "strike": 60_000}
P = period(date(2026, 11, 26))
T = P["cut"] + 2


def book(ts=T, bid=50000, ask=52000, quantity=40):
    return {
        "bids": [[bid, quantity * SCALE]],
        "asks": [[ask, 200 * SCALE]],
        "source_ms": ts * 1000,
        "received_ms": ts * 1000 + 50,
        "hash": str(ts),
        "minimum": 5 * SCALE,
        "tick": 1000,
    }


def decision():
    candidate = dict(M, bid=0.05, ask=0.052, probability=0.125)
    return {**P, "formal": True, "chosen": candidate, "reason": "", "at": T}


def trade(ts, size, identity, **override):
    return dict(
        {
            "timestamp": ts,
            "size": size,
            "price": 0.05,
            "side": "SELL",
            "condition_id": "0xabc",
            "token_id": "2",
            "transaction_hash": identity,
            "proxy_wallet": "watch",
        },
        **override,
    )


@pytest.fixture
def ledger(tmp_path):
    l = TailLedger(tmp_path / "test.db")
    yield l
    l.close()


def row(l):
    return dict(l.db.execute("SELECT * FROM rounds").fetchone())


def funded(l):
    l.decide(decision(), book(), T * 1000 + 100)
    l.observe_prints(P["day"], [trade(T + 3, 140, "fill")], T + 5)
    assert row(l)["filled"] == 100 * SCALE


def test_same_entry_cash_queue_and_replay(ledger):
    ledger.decide(decision(), book(), T * 1000 + 100)
    ledger.decide(decision(), book(), T * 1000 + 200)
    amounts = lambda: [a["available"] for a in TailLedger.snapshot(ledger.path, T)["accounts"]]
    assert amounts() == [995, 995]
    wrong = [
        trade(T, 30, "old"),
        trade(T + 1, 100, "other", token_id="3"),
        trade(T + 1, 100, "buy", side="BUY"),
    ]
    ledger.observe_prints(P["day"], wrong + [trade(T + 1, 25, "first")], T + 1)
    assert (row(ledger)["ahead"], row(ledger)["filled"]) == (15 * SCALE, 0)
    ledger.observe_prints(P["day"], [trade(T + 1, 25, "first"), trade(T + 2, 35, "second")], T + 2)
    assert row(ledger)["filled"] == 20 * SCALE
    reopened = TailLedger(ledger.path)
    reopened.observe_prints(P["day"], [trade(T + 2, 35, "second")], T + ORDER_LIFE + INDEX_GRACE + 1)
    assert row(reopened)["filled"] == 20 * SCALE and row(reopened)["status"] == "EXPIRED"
    assert amounts() == [999, 999]
    reopened.close()


def test_exit_depth_fees_two_observations_and_official_settlement(ledger):
    funded(ledger)
    fee = (Decimal(".01"), 1)
    for t in (T + 20, T + 30):
        ledger.position_book(row(ledger), book(t, bid=120000, ask=130000, quantity=3), fee)
    assert not row(ledger)["recovered_qty"]
    first = book(T + 42, bid=120000, ask=130000, quantity=90)
    ledger.position_book(row(ledger), first, fee)
    ledger.position_book(row(ledger), first, fee)
    assert not row(ledger)["recovered_qty"]
    ledger.position_book(row(ledger), book(T + 58, bid=120000, ask=130000, quantity=90), fee)
    r = row(ledger)
    assert r["proceeds"] >= 5 * SCALE and 41 * SCALE < r["recovered_qty"] < 43 * SCALE and r["exit_fee"] > 0
    ledger.settle(r, {"payout": 0}, P["end"] - 1)
    assert row(ledger)["settlement"] is None
    ledger.settle(r, {"payout": 0}, P["end"] + 60)
    ledger.settle(r, {"payout": 0}, P["end"] + 90)
    a, b = TailLedger.snapshot(ledger.path, P["end"] + 91)["accounts"]
    assert a["realized"] == -5 and a["available"] == 995
    assert 0 <= b["realized"] < 0.01 and b["equity"] == pytest.approx(1000 + b["realized"])
    assert b["fees"] > 0 and b["settled"] == a["settled"] == 1


def test_ranking_and_clock_boundaries(ledger):
    assert period(date(2026, 6, 1))["end"] % 86400 == 16 * 3600
    assert P["end"] % 86400 == 17 * 3600
    assert next_period(P["cut"] - 1)["day"] == P["day"]
    assert next_period(P["cut"] + DECISION_WINDOW)["day"] != P["day"]
    candidates = [M, dict(M, token="3", strike=59_000)]
    returns = [0.9] * 65 + [1.1] * 300
    _, c, reason = select_candidate(
        candidates, {"2": {"price": 0.045}, "3": {"price": 0.055}}, returns, 61_000
    )
    assert c["token"] == "3" and not reason
    ledger.decide(dict(decision(), formal=False), book(), T * 1000)
    ledger.decide(decision(), book(), (P["cut"] + DECISION_WINDOW) * 1000)
    assert not ledger.seen(P["day"])
    with pytest.raises(ValueError):
        ledger.decide(decision(), book(0), T * 1000)


def test_public_input_guards(monkeypatch):
    raw = dict(
        asset_id="2",
        market="0xabc",
        timestamp=100000,
        bids=[],
        asks=[],
        tick_size=".001",
        min_order_size="5",
    )
    with pytest.raises(ValueError):
        parse_book(raw, M, 200000)
    with pytest.raises(ValueError):
        parse_book(dict(raw, asset_id="3"), M, 100001)
    anchor = 1800000000
    spans = 86400000
    bars = [
        [anchor * 1000 - (366 - i) * spans, 0, 0, 0, 100, 0, anchor * 1000 - (365 - i) * spans - 1]
        for i in range(367)
    ]
    s, h = close_history(bars, anchor)
    assert s == 100 and len(h) == 365
    with pytest.raises(ValueError):
        close_history(bars[:100] + bars[101:], anchor)
    resolved = {
        "slug": "daily-no",
        "conditionId": "0xabc",
        "closed": True,
        "umaResolutionStatus": "resolved",
        "outcomes": '["Yes","No"]',
        "clobTokenIds": '["1","2"]',
        "outcomePrices": '["1","0"]',
    }
    monkeypatch.setattr("polybot2other.tail_market.public_json", lambda *args: resolved)
    feed = PublicFeed()
    assert feed.resolution(dict(slug="daily-no", token="2", condition_id="0xabc"))["payout"] == 0
    resolved["umaResolutionStatus"] = "proposed"
    assert feed.resolution(dict(slug="daily-no", token="2", condition_id="0xabc")) is None


def test_runner_entry_through_public_feed(ledger, monkeypatch):
    class Feed:
        def scan(self, p, now):
            return decision()

        def book(self, m):
            return book()

        def trades(self, r):
            return [trade(T + 1, 43, "partial")]

    runner = TailRunner(ledger, Feed())
    clock = [T + 0.2]
    monkeypatch.setattr("polybot2other.tail_paper.time.time", lambda: clock[0])
    monkeypatch.setattr("polybot2other.tail_paper.time.time_ns", lambda: int(clock[0] * 10**9))
    runner.tick(T)
    assert row(ledger)["status"] == "QUEUED"
    clock[0] = T + 10
    runner.tick(T + 10)
    assert row(ledger)["filled"] == 3 * SCALE


def test_reference_price_discards_incomplete_buckets(monkeypatch):
    from polybot2other.tail_market import reference_price

    calls = []

    def fetch(url, params):
        calls.append(params["as_of"])
        if len(calls) == 1:
            return {"data": [{"timestamp": 990, "resolution_seconds": 60, "price": 0.51}]}
        return {"data": [{"timestamp": 930, "resolution_seconds": 60, "price": 0.051}]}

    monkeypatch.setattr("polybot2other.tail_market.public_json", fetch)
    assert reference_price("2", 1000) == {"price": 0.051, "start": 930, "width": 60}
    assert calls == [999, 989]


def test_tape_boundary_and_official_condition(monkeypatch):
    def tape(url, params):
        assert params["condition"] == "0xabc" and params["taker_only"] == "true"
        if "cursor" not in params:
            return {
                "data": [trade(T + 3, 2, "a")],
                "pagination": {"has_more": True, "next_cursor": "page2"},
            }
        return {"data": [trade(T + 2, 8, "b"), trade(T - 1, 99, "old")], "pagination": {"has_more": False}}

    monkeypatch.setattr("polybot2other.tail_market.public_json", tape)
    current = {"token": "2", "condition_id": "0xabc", "placed_ms": T * 1000 + 100}
    assert len(PublicFeed().trades(current)) == 2


def test_unconfirmed_fill_keeps_reservation_and_gap_clears_exit_watch(ledger):
    ledger.decide(decision(), book(), T * 1000 + 100)
    ledger.issue(P["day"], "公开成交索引暂不可用")
    hold, recover = TailLedger.snapshot(ledger.path, T + 2000)["accounts"]
    assert hold["reserve"] == recover["reserve"] == 5
    ledger.observe_prints(P["day"], [trade(T + 1, 140, "tx")], T + 2200)
    fee = (Decimal(0), 1)
    ledger.position_book(row(ledger), book(T + 2210, bid=110000, ask=120000, quantity=100), fee)
    assert row(ledger)["exit_watch"] is not None
    ledger.issue(P["day"], "盘口读取中断")
    ledger.position_book(row(ledger), book(T + 2220, bid=110000, ask=120000, quantity=100), fee)
    assert row(ledger)["recovered_qty"] == 0


def test_unfilled_winner_is_recorded_without_crediting_either_wallet(ledger):
    ledger.decide(decision(), book(), T * 1000 + 100)
    ledger.observe_prints(P["day"], [], T + ORDER_LIFE + INDEX_GRACE + 1)
    assert ledger.active(T + 3000) == []

    class Feed:
        def resolution(self, market):
            return {"payout": SCALE, "condition": market["condition_id"]}

    TailRunner(ledger, Feed()).advance_positions(P["end"] + 5)
    snap = TailLedger.snapshot(ledger.path, P["end"] + 8)
    assert snap["coverage"] == dict(observed=1, ordered=1, filled=0, unfilled_resolved=1, unfilled_wins=1)
    assert all(a["realized"] == 0 and a["available"] == 1000 for a in snap["accounts"])
    assert ledger.active(P["end"] + 9) == []


def test_multiday_outage_records_missed_windows_without_simulating_old_orders(ledger, monkeypatch):
    ledger.remember("scheduled", P)
    now = P["cut"] + 3 * 86400 - 30
    monkeypatch.setattr("polybot2other.tail_paper.time.time", lambda: now)
    runner = TailRunner(ledger, PublicFeed())
    monkeypatch.setattr(runner.feed, "scan", lambda p, t: {"day": p["day"]})
    runner.tick(now)
    snap = TailLedger.snapshot(ledger.path, now)
    assert len(snap["rounds"]) == 3
    assert all(r["status"] == "MISSED" and r["placed_ms"] is None for r in snap["rounds"])
    assert snap["coverage"]["ordered"] == 0
