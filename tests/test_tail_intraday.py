from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
from itertools import pairwise
from urllib.error import HTTPError

import pytest

from polybot2other.tail_intraday_ledger import IntradayLedger, baseline_periods
from polybot2other.tail_intraday_market import (
    ENTRY_GRACE,
    INTERVAL,
    fill_closes,
    horizon_history,
    sample_times,
    upcoming,
)
from polybot2other.tail_intraday_paper import IntradayRunner
from polybot2other.tail_market import NY, SCALE, period
from polybot2other.tail_quotes import DailyQuotes

END = period(date(2026, 11, 26))["end"]
CUT = END - 12 * 3600
M = {"token": "2", "condition": "0xabc", "slug": "daily-no", "strike": 54_000}


def signal(cut, reason=""):
    chosen = dict(M, mid=0.05, bid=0.049, ask=0.051, probability=0.12, hits=44)
    p = upcoming(cut)
    view = {
        **p,
        "at": cut + 1,
        "samples": 365,
        "chosen": chosen,
        "formal": True,
        "strikes": [chosen],
        "reason": reason,
    }
    book = {
        "bids": [[49_000, 20 * SCALE]],
        "asks": [[51_000, 200 * SCALE]],
        "tick": 1000,
        "minimum": 5 * SCALE,
        "received_ms": cut * 1000 + 500,
        "source_ms": cut * 1000,
        "hash": "test",
    }
    return view, book


def print_fill(cut, size):
    return {
        "timestamp": cut + 2,
        "side": "SELL",
        "size": size,
        "price": 0.049,
        "condition_id": "0xabc",
        "token_id": "2",
        "transaction_hash": "test",
        "proxy_wallet": "test",
    }


def test_same_horizon_through_dst_and_expiry(tmp_path):
    from datetime import datetime

    end = period(date(2026, 11, 3))["end"]
    p = upcoming(end - 8 * 3600)
    pairs = sample_times(p)
    assert len({b for _, b in pairs}) == 365
    assert all(
        b - a == 8 * 3600 and b <= p["cut"] and datetime.fromtimestamp(b, NY).hour == 12
        for a, b in pairs
    )
    assert any(b - d == 25 * 3600 for (_, b), (_, d) in pairwise(pairs))
    assert upcoming(end - 300)["end"] == end and upcoming(end)["end"] > end

    def reader(a, b):
        return [(t, 1 + t / 1e9) for t in range(a, b + 1, INTERVAL)]

    with closing(IntradayLedger(tmp_path / "db")) as l:
        spot, ratios = horizon_history(l.db, p, reader)
        assert spot == 1 + p["cut"] / 1e9 and ratios == [
            (1 + b / 1e9) / (1 + a / 1e9) for a, b in pairs
        ]
        target = pairs[1][1]
        with l.db:
            l.db.execute("delete from closes where at=?", (target,))
        calls = []

        def repair(a, b):
            calls.append((a, b))
            return reader(a, b)

        fill_closes(l.db, pairs[-1][0], p["cut"], repair)
        assert calls == [(target, target)]
        assert l.db.execute("select max(at) from closes").fetchone()[0] == p["cut"]


def test_runner_retries_skips_and_shares_one_budget_per_expiry(tmp_path, monkeypatch):
    clock = [CUT + 1]
    monkeypatch.setattr("time.time", lambda: clock[0])
    monkeypatch.setattr("time.time_ns", lambda: int(clock[0] * 1e9))
    monkeypatch.setattr("polybot2other.tail_intraday_paper.read_baseline", lambda _: {})
    scanned = []

    class Feed:
        def scan_slot(self, db, p):
            scanned.append(p["cut"])
            if len(scanned) == 1:
                raise ValueError("盘口已过期")
            return signal(p["cut"], "机会不足" if p["cut"] == CUT else "")

        def trades(self, row):
            return [print_fill(CUT + INTERVAL, 30)]

        def book(self, m):
            return signal(CUT)[1]

    path = tmp_path / "fast.db"
    with closing(IntradayLedger(path)) as l:
        r = IntradayRunner(l, Feed())
        r.tick(clock[0])
        assert not l.seen(str(CUT))
        clock[0] += 12
        r.tick(clock[0])
        r.tick(clock[0])
        assert scanned == [CUT, CUT]
        clock[0] = CUT + INTERVAL + 1
        r.tick(clock[0])
    with closing(IntradayLedger(path)) as l:
        r = IntradayRunner(l, Feed())
        clock[0] += 5
        r.tick(clock[0])
        clock[0] = CUT + INTERVAL * 2 + 1
        r.tick(clock[0])
        d = l.snapshot(path, clock[0])
        assert d["coverage"] == {"checks": 3, "missed": 0, "orders": 1, "fills": 1}
        assert d["decisions"][0]["reason"] == "本期已有买入，继续管理持仓"
        for a in d["accounts"]:
            assert a["open_cost"] == 0.49 and a["exposure"] <= 5 and a["entries"] == 1
        assert (
            d["periods"][0]["fast"]["filled"] == 1
            and d["periods"][0]["baseline"] is None
        )


def test_expired_unfilled_can_retry_partial_is_final_and_no_late_orders(tmp_path):
    with closing(IntradayLedger(tmp_path / "db")) as l:

        def run(c):
            v, b = signal(c)
            l.record_slot(v, b, c * 1000 + 650)

        run(CUT)
        run(CUT + 300)
        l.observe_prints(str(CUT), [], CUT + 1210)
        run(CUT + 1500)
        l.observe_prints(str(CUT + 1500), [print_fill(CUT + 1500, 30)], CUT + 2800)
        run(CUT + 3000)
        v, b = signal(END - 300)
        l.record_slot(v, b, END * 1000 + 1)
        d = l.snapshot(l.path, END + 2)
        assert d["coverage"] == {"checks": 4, "missed": 1, "orders": 2, "fills": 1}
        assert d["decisions"][0]["status"] == "MISSED"
        assert all(a["open_cost"] == 0.49 for a in d["accounts"])


def test_concurrent_same_decision_is_atomic(tmp_path):
    path = tmp_path / "db"
    with closing(IntradayLedger(path)):
        pass

    def save(_):
        with closing(IntradayLedger(path)) as l:
            l.record_slot(*signal(CUT), CUT * 1000 + 650)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(save, range(2)))
    d = IntradayLedger.snapshot(path, CUT + 2)
    assert d["coverage"]["checks"] == d["coverage"]["orders"] == 1


def test_missed_slot_is_not_replayed(tmp_path, monkeypatch):
    now = CUT + ENTRY_GRACE + 2
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("polybot2other.tail_intraday_paper.read_baseline", lambda _: {})

    class NoHistory:
        def scan_slot(self, *_):
            raise AssertionError("cannot backfill a past entry")

    with closing(IntradayLedger(tmp_path / "db")) as l:
        l.start_at(CUT + 1)
        r = IntradayRunner(l, NoHistory())
        r.tick(now)
        assert l.snapshot(l.path, now)["decisions"][0]["status"] == "MISSED"
    with pytest.raises(ValueError, match="原版"):
        baseline_periods(
            {
                "mode": "PAPER_ONLY",
                "strategy": "TAIL_R1_DAILY_5M_PAPER_V1",
                "heartbeat": now,
                "rounds": [],
            },
            now,
        )


def test_quote_clock_stale_rate_limit_and_period_change(monkeypatch):
    clock = [CUT + 1]
    monkeypatch.setattr("time.time", lambda: clock[0])
    q = DailyQuotes(upcoming)
    responses = [
        None,
        ValueError("无新鲜报价"),
        HTTPError("https://example.test", 429, "busy", {"Retry-After": "11"}, None),
        ValueError("未上市"),
    ]

    def feed(p, pool):
        e = responses.pop(0)
        if e:
            raise e
        return {**p, "spot": 50000, "rows": [], "quoted": 1, "total": 2}

    monkeypatch.setattr(q, "collect", feed)
    assert q.scan(None) == 3
    first = q.state
    clock[0] += 3
    assert (
        q.scan(None) == 3
        and not q.state["ok"]
        and q.state["at"] == first["at"]
        and q.state["count"] == 1
    )
    assert q.scan(None) == 11
    clock[0] = END + 1
    assert q.scan(None) == 3 and q.state["day"] != first["day"] and "at" not in q.state


def test_scan_loop_uses_start_to_start_and_does_not_catch_up(monkeypatch):
    q = DailyQuotes(upcoming)
    clock = [0.0]

    class Stop:
        def is_set(self):
            return len(starts) >= 6

        def wait(self, n):
            clock[0] += n

    starts = []

    def collect(period, pool):
        starts.append(clock[0])
        clock[0] += 4.1 if len(starts) == 2 else 0.35
        if len(starts) in (3, 5):
            seconds = "10" if len(starts) == 3 else "3"
            raise HTTPError(
                "https://example.test", 429, "busy", {"Retry-After": seconds}, None
            )
        return {**period, "rows": [], "quoted": 1, "total": 2}

    monkeypatch.setattr(q, "collect", collect)
    monkeypatch.setattr("time.monotonic", lambda: clock[0])
    q.run(Stop())
    assert starts == pytest.approx([0, 3, 7.1, 17.45, 20.45, 23.8])


def test_offline_intervals_leave_missed_records_without_hypothetical_trades(tmp_path):
    with closing(IntradayLedger(tmp_path / "db")) as ledger:
        first = ledger.start_at(CUT + 1)
        ledger.record_slot(*signal(first), first * 1000 + 650)
    with closing(IntradayLedger(tmp_path / "db")) as ledger:
        ledger.record_downtime(first, first + 900, first + 901)
        ledger.record_downtime(first, first + 900, first + 903)
        view = ledger.snapshot(ledger.path, first + 904)
        assert view["coverage"] == {"checks": 1, "missed": 2, "orders": 1, "fills": 0}
        assert [r["cut"] for r in view["decisions"]] == [CUT + 600, CUT + 300, CUT]


def test_batch_book_ignores_stale_tokens_and_rejects_an_unrequested_token(monkeypatch):
    import io
    import json

    from polybot2other.tail_quotes import market_books

    market2 = {**M, "token": "3", "condition": "0xdef"}
    source = CUT * 1000
    valid = {
        "asset_id": "2",
        "market": "0xabc",
        "timestamp": str(source),
        "tick_size": "0.001",
        "min_order_size": "5",
        "hash": "receipt",
        "bids": [{"price": "0.049", "size": "10"}],
        "asks": [{"price": "0.051", "size": "20"}],
    }
    values = [
        valid,
        {
            **valid,
            "asset_id": "3",
            "market": "0xdef",
            "timestamp": str(source - 61_000),
        },
    ]

    def respond(request, timeout):
        assert request.full_url.endswith("/books")
        assert json.loads(request.data) == [{"token_id": "2"}, {"token_id": "3"}]
        return io.BytesIO(json.dumps(values).encode())

    monkeypatch.setattr("polybot2other.tail_quotes.urlopen", respond)
    monkeypatch.setattr("time.time_ns", lambda: source * 1_000_000)
    books = market_books([M, market2])
    assert list(books) == ["2"] and books["2"]["bids"][0] == (49_000, 10 * SCALE)
    values[1]["asset_id"] = "unknown"
    with pytest.raises(ValueError, match="不匹配"):
        market_books([M, market2])
