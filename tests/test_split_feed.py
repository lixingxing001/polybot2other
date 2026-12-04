import json
from datetime import datetime, timezone

import pytest

from polybot2other import split_feed as feed
from polybot2other import split_paper as worker


START = 1_700_000_100
CONDITION = "0x" + "a" * 64
TX = "0x" + "b" * 64


def iso(second):
    return datetime.fromtimestamp(second, timezone.utc).isoformat()


def market(start=START):
    return {"slug": f"btc-updown-5m-{start}", "condition": CONDITION, "start": start,
            "end": start + 300, "up": "11", "down": "22"}


def gamma():
    return {"slug": market()["slug"], "conditionId": CONDITION, "eventStartTime": iso(START),
            "endDate": iso(START + 300), "outcomes": '["Down","Up"]', "clobTokenIds": '["22","11"]',
            "closed": True, "umaResolutionStatus": "resolved", "outcomePrices": '["0","1"]'}


def trade(at):
    return {"token_id": "11", "condition_id": CONDITION, "slug": market()["slug"],
            "proxy_wallet": "0x" + "8" * 40,
            "transaction_hash": TX, "side": "BUY", "outcome": "Up",
            "timestamp": at, "price": 0.52, "size": 9}


def test_gamma_identity_finality_and_fee_contract():
    m = market()
    row = gamma()
    assert feed.metadata(row, START) == m
    assert feed.official_result(row, m) == "Up"
    assert feed.official_result({**row, "closed": False}, m) is None
    assert feed.official_result({**row, "umaResolutionStatus": "proposed"}, m) is None
    assert feed.official_result({**row, "outcomePrices": [0.5, 0.5]}, m) == "Void"
    with pytest.raises(ValueError):
        feed.official_result(row, {**m, "up": "22", "down": "11"})
    with pytest.raises(ValueError):
        feed.metadata({**row, "eventStartTime": iso(START + 300)}, START)
    fee = {"t": [{"t": "11", "o": "Up"}, {"t": "22", "o": "Down"}], "c": CONDITION,
           "ao": True, "fd": {"r": 0.05, "e": 1, "to": True}}
    assert feed.fee_rate(fee, m) == 0.05
    with pytest.raises(ValueError):
        feed.fee_rate({**fee, "fd": {**fee["fd"], "to": False}}, m)


def test_taker_tape_caps_time_and_conservatively_collapses_duplicates(monkeypatch):
    m = market()
    calls = []
    def get(_url, params):
        calls.append(dict(params))
        if "cursor" in params:
            return {"data": [trade(START + 10), trade(START - 3)], "pagination": {"has_more": True}}
        return {"data": [trade(START + 21), trade(START + 10)],
                "pagination": {"has_more": True, "next_cursor": "next"}}
    monkeypatch.setattr(feed, "public_json", get)
    rows = feed.SplitFeed().trades(m, START, START + 20)
    assert len(rows) == 1 and rows[0]["size"] == 9
    assert calls[0]["taker_only"] == "true" and calls[0]["side"] == "BUY"
    assert len(calls) == 2 and "user" not in calls[0]


@pytest.mark.parametrize("invalid", [
    {"side": "SELL"}, {"token_id": "22"}, {"outcome": "Down"},
    {"condition_id": "0x" + "c" * 64}, {"slug": "other-market"},
    {"transaction_hash": "unknown"}, {"proxy_wallet": "unknown"},
    {"price": 1.01}, {"size": 0},
])
def test_maker_evidence_only_accepts_verified_public_taker_buys(invalid):
    row = trade(START)
    assert feed.print_row(row, market())["token"] == "11"
    with pytest.raises(ValueError):
        feed.print_row({**row, **invalid}, market())


def test_order_book_identity_fee_and_levels():
    b = {"asset_id": "11", "market": CONDITION, "timestamp": 1000, "tick_size": "0.01",
         "min_order_size": "5", "bids": [{"price": "0.50", "size": "10"}],
         "asks": [{"price": "0.51", "size": "15"}]}
    both = [b, {**b, "asset_id": "22"}]
    book = feed.book_rows(both, market(), .05, 1150)["11"]
    assert book["bids"] == [(0.5, 10)] and book["fee_rate"] == .05
    assert book["min_size"] == 5 and book["source_ms"] == 1000 and book["received_ms"] == 1150
    with pytest.raises(ValueError):
        feed.book_rows([b, b], market(), .05, 1150)
    with pytest.raises(ValueError):
        feed.book_rows(both, market(), .05, 90_000)


def test_worker_restart_time_fence_missing_feed_and_settlement_retry(monkeypatch, tmp_path):
    now = [START * 1000 + 1000]
    monkeypatch.setattr(worker, "clock_ms", lambda: now[0])

    class Public:
        failed = False
        stale = False
        resolved = False
        windows = []

        def market(self, start):
            return market(start), .05

        def trades(self, m, lo, hi, *, leader):
            assert leader is True
            self.windows.append((m["start"], lo, hi))
            if self.failed:
                raise ValueError("公开成交流暂不可用")
            return []

        def books(self, m, rate):
            source = now[0] - (4000 if self.stale else 0)
            return {m[s]: {"bids": [(.49, 10)], "asks": [(.51, 12)], "source_ms": source,
                           "received_ms": now[0], "tick": .01, "min_size": 5, "fee_rate": rate}
                    for s in ("up", "down")}

        def resolve(self, m):
            return "Down" if self.resolved else None

    class Ledger:
        calls = []
        settled = []

        def unsettled(self):
            return [market(START - 300)] if not self.settled else []

        def process(self, m, books, leader, ms):
            self.calls.append((m["start"], leader))

        def set_health(self, h):
            pass

        def settle(self, slug, winner, ms):
            self.settled.append((slug, winner))

        def snapshot(self, ms):
            return {"accounts": []}

    f, ledger = Public(), Ledger()
    w = worker.SplitWorker(ledger, f, started_ms=now[0])
    try:
        snap = w.step()
        assert not f.windows and not ledger.settled
        now[0] += 2000
        snap = w.step()
        assert snap["health"]["ok"] and snap["health"]["quotes"]["Up"]["bid"] == .49
        assert snap["health"]["quotes_fresh"]
        assert all(a == start - 300 for start, a, _ in f.windows)
        assert dict(ledger.calls[-2:]) == {START: [], START + 300: []}
        assert snap["health"]["wallet_ms"] == now[0]
        f.stale = True
        now[0] += 1000
        snap = w.step()
        assert snap["health"]["ok"] and not snap["health"]["quotes_fresh"]
        f.failed = True
        f.resolved = True
        now[0] += 16_000
        snap = w.step()
        assert not snap["health"]["ok"] and "公开成交流" in snap["health"]["errors"][0]
        current = next(r for r in ledger.calls[-2:] if r[0] == START)
        assert current[1] is None
        assert ledger.settled == [(market(START - 300)["slug"], "Down")]
        path = tmp_path / "status.json"
        worker.publish(path, snap)
        published = json.loads(path.read_text())
        assert published["mode"] == "PAPER_ONLY" and published["strategy_id"] == "ARCSINE_SPLIT_COPY_PAPER_V3"
    finally:
        w.close()


@pytest.mark.parametrize("lead,wait", [(-10, 0), (0, 0), (316, 316), (500, 500), (501, 0)])
def test_scan_waits_only_for_small_public_clock_lead(monkeypatch, tmp_path, lead, wait):
    received = START * 1000 - 1000
    now = [received]
    monkeypatch.setattr(worker, "clock_ms", lambda: now[0])
    delays = []

    def sleep(seconds):
        delays.append(round(seconds * 1000))
        now[0] += delays[-1]

    monkeypatch.setattr(worker.time, "sleep", sleep)

    class Quotes:
        def market(self, start):
            return market(start), .05

        def books(self, m, rate):
            return {m[s]: {"source_ms": received + lead, "received_ms": received}
                    for s in ("up", "down")}

    w = worker.SplitWorker(None, Quotes(), started_ms=received)
    try:
        _, books, _, times, errors = w.scan_market(START, received)
        assert not errors and delays == ([wait] if wait else [])
        assert times["books_ms"] == received
        for q in books.values():
            assert q == {"source_ms": received + lead, "received_ms": received}
            assert worker.book_time_valid(q, now[0]) == (lead <= 500)
    finally:
        w.close()


def test_wallet_query_includes_buys_and_sells_and_rejects_another_wallet(monkeypatch):
    m = market()
    sell = {**trade(START), "side": "SELL", "proxy_wallet": feed.WALLET}
    def get(_url, params):
        assert params["user"] == feed.WALLET and "side" not in params
        assert params["taker_only"] == "false" and params["condition"] == CONDITION
        return {"data": [sell, sell, {**sell, "side":"BUY"}], "pagination": {"has_more": False}}

    monkeypatch.setattr(feed, "public_json", get)
    rows = feed.SplitFeed().trades(m, START, START + 20, leader=True)
    assert len(rows) == 2 and {r["side"] for r in rows} == {"SELL", "BUY"}
    for invalid in ({"proxy_wallet": "0x" + "7" * 40}, {"side": "OTHER"}, {"token_id": "22"}):
        with pytest.raises(ValueError):
            feed.print_row({**sell, **invalid}, m, leader=True)
