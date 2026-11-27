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


def trade(at, *, leader=False):
    return {"token_id": "11", "condition_id": CONDITION, "slug": market()["slug"],
            "proxy_wallet": feed.WALLET if leader else "0x" + "8" * 40,
            "transaction_hash": TX, "side": "SELL" if leader else "BUY", "outcome": "Up",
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


def test_wallet_maker_sells_and_identity(monkeypatch):
    def get(_url, params):
        assert params["user"] == feed.WALLET and params["taker_only"] == "false"
        return {"data": [trade(START, leader=True)], "pagination": {"has_more": False}}
    monkeypatch.setattr(feed, "public_json", get)
    assert feed.SplitFeed().trades(market(), START, START, leader=True)[0]["side"] == "SELL"
    with pytest.raises(ValueError):
        feed.print_row({**trade(START, leader=True), "proxy_wallet": "0x" + "c" * 40}, market(), True)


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
            self.windows.append((m["start"], lo, hi))
            if self.failed and not leader:
                raise ValueError("公开成交流暂不可用")
            return [{"key": "observed", "at": hi}] if leader else []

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

        def process(self, m, books, tape, leader, ms):
            self.calls.append((m["start"], tape, leader))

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
        assert all(a > START + 1 for _, a, _ in f.windows)
        assert ledger.calls[-1][2][0]["observed_ms"] == now[0]
        f.stale = True
        now[0] += 1000
        snap = w.step()
        assert snap["health"]["ok"] and not snap["health"]["quotes_fresh"]
        f.failed = True
        f.resolved = True
        now[0] += 16_000
        snap = w.step()
        assert not snap["health"]["ok"] and "公开成交流" in snap["health"]["errors"][0]
        assert ledger.calls[-1][1] is None
        assert ledger.settled == [(market(START - 300)["slug"], "Down")]
        path = tmp_path / "status.json"
        worker.publish(path, snap)
        assert json.loads(path.read_text())["mode"] == "PAPER_ONLY"
    finally:
        w.close()
