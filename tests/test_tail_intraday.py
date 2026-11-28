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


def ladder_books(specs):
    markets, books = [], {}
    for strike, bid, ask in specs:
        token = str(strike)
        markets.append({**M, "strike": strike, "token": token, "slug": "test-"+token})
        if bid is not None:
            books[token] = {**signal(CUT)[1], "bids": [[bid, 21 * SCALE]],
                            "asks": [[ask, 250 * SCALE]], "tick": 100}
    return markets, books


def test_all_strikes_pass_then_rank_independently_from_daily_reference():
    from polybot2other.tail_intraday_market import select_intraday
    from polybot2other.tail_quotes import rank_books

    markets, books = ladder_books([(96, 64000, 66000), (92, 49000, 51000), (94, 59000, 61000),
                                   (98, 74000, 76000), (90, None, None)])
    returns = [.90]*4 + [.93]*9 + [.95]*10 + [1.05]*77
    _, classic, why = rank_books(markets, books, returns, 100)
    assert classic["strike"] == 92 and why
    rows, winner, reason = select_intraday(markets, books, returns, 100)
    checks = {r["strike"]:r for r in rows}
    assert not reason and winner["strike"] == 96 and winner["rank"] == 1
    assert winner["mid_edge_pp"] == pytest.approx(16.5)
    assert winner["bid_edge_pp"] == pytest.approx(16.6) and winner["ahead"] == 21*SCALE
    assert checks[94]["rank"] == 2 and "3 个百分点" in checks[92]["screen_reason"]
    assert "参考价" in checks[98]["screen_reason"] and "双边报价" in checks[90]["screen_reason"]


def test_exact_threshold_and_ties_are_reproducible():
    from polybot2other.tail_intraday_market import select_intraday

    markets, books = ladder_books([(96,59000,61000),(94,49000,51000),(92,49000,51000)])
    returns = [.90]*8 + [.95] + [1.1]*91
    rows, winner, reason = select_intraday(markets, books, returns, 100)
    assert not reason and winner["strike"] == 92
    assert [r["rank"] for r in rows] == [1,2,3]
    assert all(r["mid_edge_pp"] == 3 for r in rows)
    rows, winner, reason = select_intraday(markets, books, [.90]*7+[1.1]*93, 100)
    assert winner is None and len(rows)==3 and "价带内 3 档" in reason
    assert all("3 个百分点" in r["screen_reason"] for r in rows)


def test_only_executable_orders_compete_and_price_band_is_inclusive():
    from polybot2other.tail_intraday_market import select_intraday

    markets, books = ladder_books([(91,20000,40000),(92,30000,30500),(93,40050,49950),
                                   (94,60000,62000),(95,69000,71000),(96,69000,71100)])
    books["94"]["minimum"]=1000*SCALE
    rows, winner, _ = select_intraday(markets, books, [.9]*50+[1.1]*50, 100)
    by = {r["strike"]:r for r in rows}
    assert winner["strike"] == 92 and by[95]["rank"] == 2
    assert "挂买价" in by[91]["screen_reason"]
    assert "价格单位" in by[93]["screen_reason"] and "最少份额" in by[94]["screen_reason"]
    assert "参考价" in by[96]["screen_reason"]


def test_formal_scan_persists_each_strike_and_old_rows_keep_original_evidence(tmp_path, monkeypatch):
    from polybot2other import tail_intraday_market as im
    from polybot2other.tail_ledger import encode

    markets, books = ladder_books([(92,49000,51000),(94,59000,61000),(90,None,None)])
    monkeypatch.setattr(im, "horizon_history", lambda *args: (100,[.90]*12+[.93]*25+[1.05]*328))
    monkeypatch.setattr(im, "public_json", lambda *args: {})
    monkeypatch.setattr(im, "ladder", lambda *_: markets)
    monkeypatch.setattr(im, "market_books", lambda *_: books)
    feed = im.IntradayFeed()
    at=CUT*1000+600
    with closing(IntradayLedger(tmp_path/"db")) as ledger:
        # The previous version stored only the chosen point in historical decisions.
        old,_ = signal(CUT-300)
        ledger.db.execute("INSERT INTO rounds(day,event,cut,end_at,status,reason,decision) VALUES(?,?,?,?,?,?,?)",
                          ("legacy",old["event"],CUT-300,END,"SKIPPED","旧规则",
                           encode({k:v for k,v in old.items() if k!="strikes"})))
        ledger.db.commit()
        v,b = feed.scan_slot(ledger.db, upcoming(CUT))
        assert b is books["94"]
        assert ledger.record_slot(v,b,at)
        assert ledger.record_slot(v,b,at+10)
        row=ledger.decision_detail(ledger.path,CUT)
        assert row["selection_policy"] == im.SELECTION and row["placed_ms"] == at
        assert row["chosen"]["strike"] == 94 and row["previous_cut"] == CUT-300
        assert len(row["strikes"])==3 and row["strikes"][0]["screen_reason"]
        assert row["status"]=="QUEUED" and not row["filled"]
        for x in books.values():
            x["source_ms"]+=300000
            x["received_ms"]+=300000
        v,b = feed.scan_slot(ledger.db, upcoming(CUT+300))
        ledger.record_slot(v,b,at+300000)
        blocked=ledger.decision_detail(ledger.path,CUT+300)
        assert "排队" in blocked["reason"] and blocked["placed_ms"] is None and len(blocked["strikes"])==3
        oldrow=ledger.decision_detail(ledger.path,CUT-300)
        assert oldrow["strikes"] is None and oldrow["chosen"]["mid"] == .05 and oldrow["next_cut"]==CUT
        assert ledger.decision_detail(ledger.path,END+300) is None
    snap=IntradayLedger.snapshot(tmp_path/"db",CUT+301)
    assert snap["coverage"]["orders"]==1 and snap["all_strikes_since"]==CUT
    assert "strikes" not in snap["decisions"][0]


def test_proxy_reads_fixed_intraday_history_path_and_checks_returned_slot():
    import io
    import json
    from email.message import Message
    from http import HTTPStatus
    from unittest.mock import Mock, patch
    from polybot2other.web import Handler

    handler=object.__new__(Handler)
    handler._send_json=Mock(); handler._send_error_json=Mock()
    path="/api/tail-r1/intraday/decision"
    with patch("polybot2other.web.HTTPConnection") as connect:
        for query in ("","?cut=-300",f"?cut={CUT+1}",f"?cut={CUT}&cut={CUT+300}","?cut=/api/status"):
            handler.path=path+query
            handler._public_paper_snapshot()
            assert handler._send_error_json.call_args.args[0]==HTTPStatus.BAD_REQUEST
        connect.assert_not_called()
        handler.path=f"{path}?cut={CUT}"
        conn=connect.return_value
        for returned in (CUT+300,CUT):
            payload={"cut":returned,"mode":"PAPER_ONLY","strategy":"TAIL_R1_DAILY_5M_PAPER_V1"}
            response=io.BytesIO(json.dumps(payload).encode())
            response.headers=Message();response.status=200
            conn.getresponse.return_value=response
            handler._public_paper_snapshot()
            conn.request.assert_called_with("GET",f"/api/decision/{CUT}")
            if returned==CUT:
                handler._send_json.assert_called_once_with(payload,True)
            else:
                assert handler._send_error_json.call_args.args[0]==HTTPStatus.SERVICE_UNAVAILABLE


@pytest.mark.parametrize("after", ["buy", "stale", "moved", "thin", "late", "fee", "future"])
def test_direct_comparison_prices_real_arrival_and_keeps_separate_wallet(tmp_path, monkeypatch, after):
    from decimal import Decimal
    from polybot2other import tail_intraday_direct as direct
    from polybot2other.tail_intraday_market import SELECTION

    view, before = signal(CUT)
    view["selection_policy"] = SELECTION
    clock = [CUT * 1000 + 1000]
    monkeypatch.setattr(direct.time, "time_ns", lambda: clock[0] * 1_000_000)
    monkeypatch.setattr(direct.time, "sleep", lambda sec: clock.__setitem__(0, clock[0] + int(sec * 1000)))

    class Public:
        def fee(self, row):
            assert row["condition_id"] == M["condition"]
            return Decimal("0.5" if after == "fee" else "0.01"), 1

        def book(self, market):
            assert market["token"] == M["token"]
            return {**before, "source_ms": before["source_ms"] if after == "stale" else clock[0] + (700 if after == "future" else 0),
                    "received_ms": (CUT + ENTRY_GRACE) * 1000 if after == "late" else clock[0],
                    "asks": [[52_000 if after == "moved" else 50_000, (4 if after == "thin" else 220) * SCALE]]}

        def resolution(self, row):
            return {"payout": SCALE, "condition": row["condition_id"], "token": row["token"],
                    "official_status": "resolved"}

    with closing(IntradayLedger(tmp_path / "d.db")) as ledger:
        feed = Public()
        ledger.record_slot(view, before, clock[0])
        direct.compare(ledger.db, feed, view, before)
        d = direct.snapshot(ledger.db)
        assert d["checks"] == 1
        assert d["fills"] == (after == "buy")
        assert ledger.snapshot(ledger.path, CUT + 2)["coverage"]["fills"] == 0
        if after != "buy":
            assert d["available"] == 1000 and d["last"]["reason"]
            if after == "fee":
                assert "含费买价" in d["last"]["reason"]
            if after == "thin":
                assert "最少要求" in d["last"]["reason"]
            return
        entry = d["entries"][0]
        assert 0 < entry["fee"] < entry["spent"] <= 5 * SCALE
        assert entry["qty"] * 50_000 // SCALE + entry["fee"] == entry["spent"]
        direct.compare(ledger.db, feed, view, before)
        direct.compare(ledger.db, feed, {**view, "cut": CUT + 300}, before)
        assert direct.snapshot(ledger.db)["fills"] == 1
        assert direct.snapshot(ledger.db)["checks"] == 2
    with closing(IntradayLedger(tmp_path / "d.db")) as again:
        direct.resolve(again.db, feed, END)
        direct.resolve(again.db, feed, END + 600)
        settled = direct.snapshot(again.db)
        assert settled["closed"] == settled["fills"] == 1
        assert settled["realized"] == (entry["qty"] - entry["spent"]) / SCALE
        assert settled["open_cost"] == 0
        assert settled["available"] == 1000 + settled["realized"]
