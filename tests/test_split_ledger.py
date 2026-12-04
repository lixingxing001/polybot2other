from contextlib import closing
import sqlite3

import pytest

from polybot2other.split_direction import lower_probability
from polybot2other.split_ledger import SplitLedger

START = 1_800_000_000
BOOT = (START - 200) * 1000
M = {
    "slug": f"btc-updown-5m-{START}",
    "condition": "C",
    "start": START,
    "end": START + 300,
    "up": "u",
    "down": "d",
}


@pytest.fixture
def ledger(tmp_path):
    with closing(SplitLedger(tmp_path / "split.sqlite", start_ms=BOOT)) as obj:
        obj.set_paper_limit(
            5
        )  # The original $5 cohort exercises legacy execution behaviour.
        yield obj


def books(ms, bid=0.49, ask=0.51, depth=3, minimum=5):
    return {
        token: {
            "bids": [(bid, 100)],
            "asks": [(ask, depth), (0.8, 2)],
            "source_ms": ms,
            "received_ms": ms,
            "tick": 0.01,
            "min_size": minimum,
            "fee_rate": 0.05,
        }
        for token in ("u", "d")
    }


def event(key, at, side="BUY", token="u", px=0.8, size=1):
    return {
        "key": key,
        "at_ms": at,
        "token": token,
        "side": side,
        "price": px,
        "size": size,
    }


def account(obj, id, ms):
    return next(a for a in obj.snapshot(ms)["accounts"] if a["id"] == id)


def test_split_settles_real_evidence_and_deduplicates(ledger):
    ms = BOOT + 100
    ledger.process(M, books(ms), [], None, ms)
    assert account(ledger, "split", ms)["cash"] == 95
    assert account(ledger, "split", ms)["reserved"] == 5
    assert account(ledger, "direction", ms)["cash"] == 100
    assert ledger.unsettled() == [M]
    first = event("1", ms + 1000, size=1)
    ledger.process(M, books(ms + 1000), [first, first], None, ms + 1000)
    assert account(ledger, "split", ms + 1000)["fills"] == 0
    ignored = [
        event("before", ms),
        event("sell", ms + 1600, side="SELL", size=10),
        event("cheap", ms + 1500, px=0.79, size=100),
    ]
    fill = event("2", ms + 1500, size=3)
    ledger.process(M, books(ms + 2000), [fill, first, fill, *ignored], None, ms + 2000)
    a = account(ledger, "split", ms + 2000)
    assert (
        a["fills"] == 1
        and a["cash"] == 96.6
        and a["reserved"] == 4
        and a["realized"] == 0.6
    )
    assert ledger.settle(M["slug"], "Up", M["end"] * 1000 - 1) is False
    assert ledger.settle(M["slug"], "Up", M["end"] * 1000)
    assert not ledger.settle(M["slug"], "Down", (M["end"] + 1) * 1000)
    assert account(ledger, "split", M["end"] * 1000)["realized"] == -0.4
    assert ledger.unsettled() == []


@pytest.mark.parametrize("case", ["late", "crossed", "min", "expired", "marketable"])
def test_preopen_guard(ledger, case):
    ms = START * 1000 if case == "late" else BOOT + 1000
    book = books(
        ms - 3001 if case == "expired" else ms, minimum=6 if case == "min" else 5
    )
    if case == "crossed":
        book["d"]["bids"] = [(0.6, 10)]
    if case == "marketable":
        book["d"].update(bids=[(0.8, 10)], asks=[(0.82, 20)])
    ledger.process(M, book, [], None, ms)
    assert account(ledger, "split", ms)["events"] == 0


def test_restart_rebuilds_queue_and_does_not_replay_old_prints(tmp_path):
    path = tmp_path / "ledger.sqlite"
    ms = BOOT + 100
    with closing(SplitLedger(path, start_ms=BOOT)) as obj:
        obj.process(M, books(ms), [], None, ms)
        assert obj.snapshot(ms)["started_ms"] == BOOT
    later = ms + 2000
    with closing(SplitLedger(path, start_ms=later)) as obj:
        old = event("old", ms + 1000, size=50)
        obj.process(M, books(later), [old], None, later)
        assert account(obj, "split", later)["fills"] == 0
        assert account(obj, "direction", later)["fills"] == 0
        assert obj.snapshot(later)["started_ms"] == BOOT
        assert obj.snapshot(later + 6000)["accounts"][0]["equity"] is None


def test_release_from_missing_books_requires_new_public_evidence(ledger):
    ms = BOOT + 100
    ledger.process(M, books(ms), [], None, ms)
    ledger.process(M, {}, [event("unseen", ms + 1000, size=70)], None, ms + 1000)
    ledger.process(
        M, books(ms + 2000), [event("unseen", ms + 1000, size=70)], None, ms + 2000
    )
    assert account(ledger, "split", ms + 2000)["fills"] == 0
    ledger.settle(M["slug"], "Void", M["end"] * 1000)
    assert account(ledger, "split", M["end"] * 1000)["equity"] == 100


def test_old_observation_one_market_can_never_pay_twice(ledger):
    ms = BOOT + 1000
    ledger.process(M, books(ms), [], None, ms)
    with pytest.raises(ValueError, match="冲突"):
        ledger.process({**M, "down": "imposter"}, books(ms), [], None, ms)
    assert account(ledger, "split", ms)["cash"] == 95


def test_missing_public_tape_independently_resets_existing_maker_queue(ledger):
    ms = BOOT + 100
    ledger.process(M, books(ms), [], None, ms)
    ledger.process(M, books(ms + 1000), None, None, ms + 1000)
    ledger.process(
        M, books(ms + 2000), [event("during", ms + 1500, size=30)], None, ms + 2000
    )
    assert account(ledger, "split", ms + 2000)["fills"] == 0
    assert any(row["action"] == "RESET" for row in ledger.snapshot(ms + 2000)["recent"])
    ledger.process(
        M, books(ms + 3000), [event("later", ms + 2500, size=9)], None, ms + 3000
    )
    assert account(ledger, "split", ms + 3000)["fills"] == 1


def test_price_priority_maker_queue_and_late_trade_after_crossing(ledger):
    ms = BOOT + 100
    book = books(ms)
    book["u"]["asks"] = [(0.51, 999_999), (0.8, 2_000)]
    ledger.process(M, book, [], None, ms)
    assert (
        next(
            r
            for r in ledger.snapshot(ms)["recent"]
            if r["action"] == "POST" and r["side"] == "Up"
        )["queue"]
        == 2000
    )
    tape = [
        event("same", ms + 200, size=10),
        event("lower", ms + 110, size=999_999, px=0.51),
        event("through", ms + 300, size=0.75, px=0.82),
    ]
    ledger.process(M, books(ms + 500), tape, None, ms + 500)
    ledger.process(
        M, books(ms + 600), [*tape, event("delayed", ms + 150, size=100)], None, ms + 600
    )
    sale = next(r for r in ledger.snapshot(ms + 600)["recent"] if r["action"] == "SELL")
    assert sale["shares"] == 0.75 and sale["price"] == 0.8 and sale["queue"] == 0
    assert account(ledger, "split", ms + 600)["cash"] == 95.60


def test_preopen_retries_without_spamming_and_records_last_skip_once(ledger):
    ms = BOOT + 1000
    ledger.process(M, {}, None, None, ms)
    ledger.process(M, books(ms + 1000, minimum=10), [], None, ms + 1000)
    assert ledger.snapshot(ms + 1000)["recent"] == []
    for shift in (0, 1000):
        at = START * 1000 + shift
        ledger.process(M, books(at), [], None, at)
    log = ledger.snapshot(at)["recent"]
    assert (
        len(log) == 1 and log[0]["action"] == "SKIP" and "最低挂单" in log[0]["reason"]
    )


def test_completed_event_drawdown_excludes_open_market_marks_and_counts_blank(ledger):
    ledger.set_paper_limit(6)  # All five entries stay above the 5-share venue minimum after drawdowns.
    for i, winner in enumerate(["Up", "Down", "Up", "Up", "Down"]):
        start = START + 300 * i
        m = {
            **M,
            "slug": f"btc-updown-5m-{start}",
            "condition": f"C{i}",
            "start": start,
            "end": start + 300,
        }
        ms = (start - 10) * 1000
        ledger.process(m, books(ms), [], None, ms)
        if i < 4:
            ledger.process(
                m,
                books(ms + 1000),
                [event(str(i), ms + 500, px=0.81, size=1)],
                None,
                ms + 1000,
            )
        assert ledger.settle(m["slug"], winner, m["end"] * 1000)
    s = ledger.snapshot((START + 5 * 300) * 1000)
    a = s["accounts"][0]
    assert a["settled_pnl"] == 0.2 and a["cash"] == 100.2
    assert a["settled_drawdown"] == 0.4 and a["settled_events"] == 5
    assert (
        a["unfilled_events"] == 1
        and a["open_events"] == 0
        and a["fees"] == a["rebates"] == 0
    )
    assert [r["pnl"] for r in s["settlements"]] == [0, -0.2, -0.2, 0.8, -0.2]


def test_unconfirmed_settlements_cannot_exhaust_other_arm_or_overdraw(ledger):
    for i in range(21):
        start = START + i * 300
        market = {
            **M,
            "slug": f"btc-updown-5m-{start}",
            "condition": str(i),
            "start": start,
            "end": start + 300,
        }
        ms = (start - 10) * 1000
        ledger.process(market, books(ms), [], None, ms)
    at = start * 1000
    ledger.process(market, books(at), [], None, at)
    a = account(ledger, "split", at)
    assert a["cash"] == 0 and a["exposure"] == 100
    assert a["events"] == 20 and a["skipped"] == 1
    assert account(ledger, "direction", at)["cash"] == 100


def reference(ms, up_wins=95):
    return {"reference_ms": ms, "target_price": 60_000, "reference_price": 60_020,
            "seconds_left": 60, "samples": 100, "up_wins": up_wins}


@pytest.mark.parametrize(("side", "up_wins"), [("Up", 95), ("Down", 5)])
def test_direction_walks_depth_takes_fees_and_retains_its_first_fill(ledger, side, up_wins):
    ms = (START + 240) * 1000
    book = books(ms)
    selected = "u" if side == "Up" else "d"
    book[selected].update(bids=[(.46, 100)], asks=[(.48, 2), (.49, 100), (.95, 10)])
    ledger.process(M, book, None, reference(ms, up_wins), ms)
    s = ledger.snapshot(ms)
    [d] = s["direction_decisions"]
    [buy] = [r for r in s["recent"] if r["arm"] == "direction"]
    [p] = s["positions"]
    a = account(ledger, "direction", ms)
    assert d["action"] == buy["action"] == "BUY" and d["side"] == p["outcome"] == side
    assert d["probability"] == .95 and d["lower_bound"] < d["probability"]
    assert d["edge"] == pytest.approx(d["lower_bound"] - d["all_in_price"])
    assert .48 < buy["price"] < .49 and buy["shares"] > 5  # consumed both ask levels
    assert 4.99 < p["basis"] == buy["amount"] <= d["budget_usd"] == 5
    assert d["fee"] == a["fees"] == buy["fee"] > 0
    assert d["all_in_price"] == pytest.approx(buy["amount"] / buy["shares"])
    assert a["cash"] + a["exposure"] == pytest.approx(100)
    assert a["equity"] == pytest.approx(a["cash"] + p["value"])
    assert account(ledger, "split", ms)["cash"] == 100  # post-open direction never bootstraps a split

    # Even when new data points to the opposite side, preserve the first entry and its evidence.
    later = ms + 2_000
    ledger.process(M, books(later, depth=100), [], reference(later, 100 - up_wins), later)
    assert ledger.snapshot(later)["direction_decisions"] == [d]
    assert account(ledger, "direction", later)["fills"] == 1
    closed = M["end"] * 1000
    assert ledger.settle(M["slug"], side, closed)
    assert not ledger.settle(M["slug"], side, closed + 1)
    [result] = ledger.snapshot(closed)["settlements"]
    assert result["fees"] == a["fees"]
    assert result["pnl"] == pytest.approx(p["shares"] - p["basis"])
    assert account(ledger, "direction", closed)["equity"] == pytest.approx(100 + result["pnl"])


@pytest.mark.parametrize(("case", "reason"), [("ref", "过期"), ("history", "样本不足"),
                                               ("quotes", "盘口"), ("time", "不足 10 秒"),
                                               ("depth", "最低成交量"), ("fee", "3 个百分点")])
def test_direction_skip_carries_its_reason_and_never_updates_the_maker(ledger, case, reason):
    ms = (START + (299 if case == "time" else 240)) * 1000
    book = books(ms, depth=100)
    signal = reference(ms)
    if case == "ref":
        signal["reference_ms"] -= 4_001
    elif case == "history":
        signal.update(samples=59, up_wins=57)
    elif case == "quotes":
        book.pop("d")
    elif case == "depth":
        book["u"]["asks"] = [(.51, 2)]
    elif case == "fee":
        signal["up_wins"] = 70
        lower = lower_probability(70, 100)
        ask = round(lower - .034, 3)
        book["u"].update(asks=[(ask, 100)], tick=.001)
        assert lower - ask > .03
    ledger.process(M, book, [], signal, ms)
    s = ledger.snapshot(ms)
    [d] = s["direction_decisions"]
    assert d["action"] == "SKIP" and reason in d["reason"]
    assert s["positions"] == [] and all(a["cash"] == 100 for a in s["accounts"])
    assert account(ledger, "direction", ms)["skipped"] == 1
    if case == "fee":
        assert d["all_in_price"] > d["ask"] and d["edge"] < .03
    # Repeated rejections update the same market, not the sample count.
    ledger.process(M, book, [], signal, ms + 10)
    assert len(ledger.snapshot(ms + 10)["direction_decisions"]) == 1
    assert account(ledger, "direction", ms + 10)["skipped"] == 1


def test_same_market_independent_maker_and_direction_after_skip(ledger):
    ledger.process(M, books(BOOT), [], reference(BOOT), BOOT)
    a = ledger.snapshot(BOOT)
    assert a["direction_decisions"] == [] and account(ledger, "split", BOOT)["cash"] == 95
    now = (START + 240) * 1000
    ledger.process(M, {}, None, {"reason": "等待 BTC 报价"}, now)
    assert account(ledger, "direction", now)["skipped"] == 1
    later = now + 500
    ledger.process(M, books(later, depth=100), [], reference(later), later)
    assert account(ledger, "direction", later)["skipped"] == 0
    assert account(ledger, "split", later)["fills"] == 0 and account(ledger, "direction", later)["fills"] == 1
    end = M["end"] * 1000
    ledger.settle(M["slug"], "Down", end)
    results = {r["arm"]: r["pnl"] for r in ledger.snapshot(end)["settlements"]}
    assert results["split"] == 0 and -5 <= results["direction"] < -4.99
    assert account(ledger, "direction", end)["settled_drawdown"] == -results["direction"]


def test_archived_v1_copy_position_settles_once_without_funding_v2(tmp_path):
    path = tmp_path / "old.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        # Legacy table shapes and values exactly as persisted by V1, before a V2 startup.
        db.executescript("""
            CREATE TABLE markets(slug TEXT PRIMARY KEY,cond TEXT UNIQUE,start INTEGER,
                end INTEGER,up TEXT,down TEXT,winner TEXT);
            CREATE TABLE accounts(arm TEXT PRIMARY KEY,cash INTEGER);
            CREATE TABLE holdings(arm TEXT,slug TEXT,side TEXT,qty INTEGER,basis INTEGER,
                PRIMARY KEY(arm,slug,side));
            CREATE TABLE pending(slug TEXT,key TEXT,side TEXT,px INTEGER,qty INTEGER,
                at_ms INTEGER,seen_ms INTEGER,PRIMARY KEY(slug,key));
            CREATE TABLE log(id INTEGER PRIMARY KEY,arm TEXT,slug TEXT,at_ms INTEGER,
                action TEXT,side TEXT,price INTEGER,qty INTEGER,gross INTEGER,fee INTEGER,
                reason TEXT,key TEXT,queue INTEGER);
        """)
        db.execute("INSERT INTO markets VALUES(?,?,?,?,?,?,NULL)",
                   (M["slug"], M["condition"], START, M["end"], "u", "d"))
        db.execute("INSERT INTO accounts VALUES('copy',95000000)")
        db.execute("INSERT INTO holdings VALUES('copy',?,'Down',10000000,5000000)", (M["slug"],))
        db.execute("INSERT INTO log VALUES(1,'copy',?,?,'BUY','Down',490000,10000000,"
                   "4900000,100000,'旧买入','old',NULL)", (M["slug"], BOOT))
        db.execute("INSERT INTO pending VALUES(?,'unfilled','Up',450000,10000000,?,?)",
                   (M["slug"], BOOT, BOOT))

    at = (START + 10) * 1000
    with closing(SplitLedger(path, start_ms=at)) as obj:
        obj.process(M, books(at, depth=100), [], {"reason": "暂无参考价"}, at)
        s = obj.snapshot(at)
        assert {a["id"] for a in s["accounts"]} == {"split", "direction"}
        assert all(a["cash"] == 100 for a in s["accounts"]) and s["positions"] == []
        assert s["archive"]["positions"][0]["basis"] == 5
        assert {r["action"] for r in s["archive"]["recent"]} == {"BUY", "SKIP"}
        assert all(r["arm"] != "copy" for r in s["recent"]) and obj.unsettled() == [M]
    with closing(SplitLedger(path, start_ms=at + 1)) as obj:
        end = M["end"] * 1000
        assert obj.settle(M["slug"], "Down", end)
        assert not obj.settle(M["slug"], "Up", end + 1)
        s = obj.snapshot(end)
        arc = s["archive"]
        assert arc["account"]["cash"] == 105 and arc["account"]["realized"] == 5
        assert arc["settlements"][0]["pnl"] == 5 and arc["settlements"][0]["fees"] == .1
        assert sorted(r["action"] for r in arc["recent"]) == ["BUY", "SETTLE", "SKIP"]
        assert arc["positions"] == s["positions"] == s["settlements"] == []
        assert all(a["realized"] == 0 and a["equity"] == 100 for a in s["accounts"])


def test_direction_compares_executable_depth_on_both_sides_not_just_the_best_ask(ledger):
    ms = (START + 120) * 1000
    book = books(ms, bid=.19, ask=.29, depth=100)
    # Up has the higher apparent edge, but only two shares pass the fee-adjusted price limit.
    book["u"]["asks"] = [(.21, 2), (.49, 100)]
    signal = reference(ms, up_wins=50)
    ledger.process(M, book, [], signal, ms)
    [d] = ledger.snapshot(ms)["direction_decisions"]
    assert d["side"] == "Down" and d["action"] == "BUY"
    assert d["ask"] == .29 and d["all_in_price"] > .29


def test_autonomous_position_and_budget_remain_locked_across_restart(tmp_path):
    path = tmp_path / "restart.sqlite"
    ms = (START + 120) * 1000
    with closing(SplitLedger(path, start_ms=ms)) as obj:
        obj.set_paper_limit(5)
        obj.process(M, books(ms, depth=100), None, reference(ms), ms)
        s = obj.snapshot(ms)
        [decision] = s["direction_decisions"]
        [p] = s["positions"]
        assert decision["action"] == "BUY" and p["outcome"] == "Up"
    later = ms + 1000
    with closing(SplitLedger(path, start_ms=later)) as obj:
        obj.set_paper_limit(10)
        obj.process(M, books(later, depth=100), None, reference(later, 5), later)
        s = obj.snapshot(later)
        assert s["direction_decisions"] == [decision]
        assert s["positions"] == [p] and s["positions"][0]["budget_usd"] == 5
        assert account(obj, "direction", later)["fills"] == 1


def test_quarter_kelly_reduces_direction_size_with_weak_edge(ledger):
    ms = (START + 120) * 1000
    ledger.set_paper_limit(10)
    data = books(ms, bid=.37, ask=.39, depth=100, minimum=1)
    ledger.process(M, data, [], reference(ms, 52), ms)
    [row] = ledger.snapshot(ms)["direction_decisions"]
    assert row["action"] == "BUY"
    assert row["budget_usd"] == 10
    expected = 25 * (row["lower_bound"] - row["all_in_price"]) / (1 - row["all_in_price"])
    assert 1 <= row["risk_budget_usd"] == pytest.approx(expected, abs=.002)
    assert 99 > account(ledger, "direction", ms)["cash"] >= 100 - row["risk_budget_usd"]


def test_recover_principal_only_after_fresh_book_and_deduct_fees(ledger):
    ledger.set_paper_limit(10)
    t = BOOT + 100
    data = books(t)
    ledger.process(M, data, [], None, t)
    fill = event("cross", t+500, size=10, px=.82)
    ledger.process(M, books(t+1000), [fill], None, t+1000)
    s = ledger.snapshot(t+1000)
    assert [r["action"] for r in s["recent"]].count("CANCEL") == 1
    assert account(ledger,"split",t+1000)["cash"] == 98
    # The book that generated the cancellation cannot fund the hedge.
    ledger.process(M, books(t+1000), [fill], None, t+1100)
    assert account(ledger,"split",t+1100)["fills"] == 1
    changed = books(t+2000)
    changed["d"].update(bids=[(.38, 3), (.36, 10)])
    ledger.process(M, changed, [fill], None, t+2000)
    a = account(ledger,"split",t+2000)
    [sale] = [r for r in ledger.snapshot(t+2000)["recent"] if r["side"] == "Down" and r["action"] == "SELL"]
    assert 2 <= sale["amount"] < 2.01 and 5 < sale["shares"] < 6
    assert sale["fee"] > 0 and a["cash"] == pytest.approx(98 + sale["amount"])
    ledger.process(M, books(t+2500), [fill], None, t+2500)
    assert account(ledger,"split",t+2500)["fills"] == 2
    assert ledger.settle(M["slug"], "Up", M["end"]*1000)
    a = account(ledger,"split", M["end"]*1000)
    assert a["risk_settled"] == 1 and a["risk_pnl"] == pytest.approx(a["cash"]-100) and a["cash"] >= 100


def test_vanished_exit_depth_is_not_filled_and_maker_rejoins_back(ledger):
    ledger.set_paper_limit(10)
    t = BOOT + 100
    ledger.process(M, books(t), [], None, t)
    ledger.process(M, books(t+1000), [event("cross",t+500, size=10, px=.82)], None, t+1000)
    changed = books(t+2000)
    changed["d"].update(bids=[(.19, 100)], asks=[(.2, 100), (.8, 200)])
    ledger.process(M, changed, [event("during-cancel",t+1500, token="d", size=10,px=.9)],None,t+2000)
    assert account(ledger,"split",t+2000)["cash"] == 98
    new = next(r for r in ledger.snapshot(t+2000)["recent"] if r["action"] == "POST")
    assert new["side"] == "Down" and new["queue"] == 200 and new["shares"] == 10


def test_existing_market_stays_on_recorded_baseline_after_upgrade(tmp_path):
    path = tmp_path / "db"
    t = (START+60)*1000
    # Pre-existing V2 database header, before risk rules were added.
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE markets(slug TEXT PRIMARY KEY,cond TEXT UNIQUE,start INTEGER,end INTEGER,up TEXT,down TEXT,winner TEXT)")
        db.execute("INSERT INTO markets VALUES(?,?,?,?,?,?,NULL)", (M["slug"], M["condition"], START, START+300, "u", "d"))
    with closing(SplitLedger(path, start_ms=t)) as running:
        running.process(M, books(t, bid=.37,ask=.39,depth=100,minimum=1), [], reference(t,52),t)
        [row] = running.snapshot(t)["direction_decisions"]
        assert row["budget_usd"] == row["risk_budget_usd"] == 5
        assert running.settle(M["slug"], "Up", M["end"]*1000)
        a = account(running,"direction",M["end"]*1000)
        assert a["settled_events"] == 1 and a["risk_settled"] == 0


def test_recovery_runs_once_per_new_market_tick_and_cleans_up_once(ledger, monkeypatch):
    calls = []
    recover = ledger._recover

    def counted(market, quotes, at):
        calls.append((market["slug"], at))
        return recover(market, quotes, at)

    monkeypatch.setattr(ledger, "_recover", counted)
    first = BOOT + 100
    ledger.process(M, books(first), [], None, first)
    ledger.process(M, books(first + 1000), [], None, first + 1000)
    assert calls == [(M["slug"], first), (M["slug"], first + 1000)]
    statements = []
    ledger.db.set_trace_callback(statements.append)
    assert ledger.settle(M["slug"], "Up", M["end"] * 1000)
    assert not ledger.settle(M["slug"], "Up", M["end"] * 1000)
    assert sum(sql.startswith("DELETE FROM recovery_quotes") for sql in statements) == 1


def test_clock_confirmation_prevents_early_mint_and_quote_replay(ledger):
    t = BOOT + 100
    early = books(t)
    for book in early.values():
        book["source_ms"] += 316
    ledger.process(M, early, [], None, t)
    assert account(ledger, "split", t)["cash"] == 100
    ledger.process(M, early, [], None, t + 316)
    assert account(ledger, "split", t + 316)["cash"] == 95

    # A real public print may only be charged once despite repeated confirmed snapshots.
    tape = [event("one-print", t + 720, px=.83, size=1)]
    later = books(t + 500)
    for book in later.values():
        book["source_ms"] += 316
    for at in (t + 816, t + 900):
        ledger.process(M, later, tape, None, at)
    assert account(ledger, "split", t + 900)["cash"] == pytest.approx(95.8)
    assert account(ledger, "split", t + 900)["fills"] == 1


@pytest.mark.parametrize("lead,age,valid", [
    (-20, 0, True), (500, 499, False), (500, 500, True), (501, 501, False),
    (-3001, 0, False), (316, 3001, False), (0, -1, False),
])
def test_quote_clock_and_freshness_edges(lead, age, valid):
    from polybot2other.split_ledger import book_time_valid

    q = {"received_ms": BOOT, "source_ms": BOOT + lead}
    assert book_time_valid(q, BOOT + age) == valid


def test_confirmed_quote_after_market_close_cannot_backfill_direction(ledger):
    received = M["end"] * 1000 - 200
    data = books(received, depth=100)
    for book in data.values():
        book["source_ms"] = received + 316
    ledger.process(M, data, [], reference(received), received + 316)
    assert account(ledger, "direction", received + 316)["fills"] == 0
    assert not ledger.snapshot(received + 316)["direction_decisions"]


def test_direction_observes_first_executable_candidate_once_and_learns_its_official_outcome(ledger):
    at = (START + 120) * 1000
    # Independent historical raw opportunities. Future-known labels, voids and other cohorts cannot train this entry.
    for i in range(64):
        start = START - 300 * (i + 1)
        slug = f"history-{i}"
        winner = "Down" if i < 50 else "Up"
        if i == 60:
            winner = "Void"
        ledger.db.execute("INSERT INTO markets VALUES(?,?,?,?,?,?,?)",
                          (slug, slug, start, start + 300, "u", "d", winner))
        ledger.db.execute("INSERT INTO direction_candidates VALUES(?,?,?,?,?)",
                          (slug, "Down" if i == 61 else "Up", 0 if i == 62 else 1,
                           start * 1000, at + 100 if i == 63 else at - 1))
    ledger.db.commit()
    book = books(at, bid=.33, ask=.35, depth=100)
    ledger.process(M, book, [], reference(at), at)
    [row] = ledger.snapshot(at)["direction_decisions"]
    assert row["action"] == "SKIP" and row["side"] == "Up" and "保留本场观察" in row["reason"]
    assert (row["calibration_samples"], row["calibration_wins"], row["calibration_price_band"]) == (60, 10, 1)
    assert row["calibration_bound_kind"] == "lower"
    assert row["decision_bound"] == pytest.approx(lower_probability(10, 60))
    assert row["model_edge"] > 0 and row["edge"] < 0
    assert account(ledger, "direction", at)["cash"] == 100 and ledger.unsettled() == [M]
    later = at + 2_000
    ledger.process(M, books(later, bid=.22, ask=.23, depth=100), [], reference(later, 5), later)
    assert ledger.snapshot(later)["direction_decisions"] == [row]
    assert ledger.settle(M["slug"], "Up", M["end"] * 1000)
    assert ledger.db.execute("SELECT settled_ms FROM direction_candidates WHERE slug=?", (M["slug"],)).fetchone()[0] == M["end"] * 1000
    assert not ledger.unsettled() and not ledger.snapshot(M["end"] * 1000)["settlements"]


def test_split_drawdown_reduces_the_actual_stake_and_recovers_only_minted_principal(ledger):
    ledger.set_paper_limit(10)
    t = BOOT + 10
    ledger.process(M, books(t), [], None, t)
    low = books(t + 1000)
    low["d"].update(bids=[(.16, 100)], asks=[(.17, 100)])
    ledger.process(M, low, [event("sold", t + 500, px=.82, size=10)], None, t + 1000)
    assert ledger.settle(M["slug"], "Up", M["end"] * 1000)
    assert account(ledger, "split", M["end"] * 1000)["cash"] == 98
    assert account(ledger, "split", M["end"] * 1000)["current_split_budget"] == 9.8

    start = START + 600
    market = {**M, "slug": f"btc-updown-5m-{start}", "condition": "next", "start": start, "end": start + 300}
    t = (start - 10) * 1000
    ledger.process(market, books(t), [], None, t)
    split = next(r for r in ledger.snapshot(t)["recent"] if r["slug"] == market["slug"] and r["action"] == "SPLIT")
    assert split["budget_usd"] == 10 and split["amount"] == 9.8
    hedge = books(t + 1000)
    hedge["d"].update(bids=[(.21, 100)], asks=[(.22, 100)])
    ledger.process(market, hedge, [event("next-sell", t + 500, px=.83, size=10)], None, t + 1000)
    assert next(r for r in ledger.snapshot(t + 1000)["recent"] if r["slug"] == market["slug"])["action"] == "CANCEL"
    for b in hedge.values():
        b.update(received_ms=t + 2000, source_ms=t + 2000)
    ledger.process(market, hedge, [], None, t + 2000)
    ledger.settle(market["slug"], "Up", market["end"] * 1000)
    assert 98 <= account(ledger, "split", market["end"] * 1000)["cash"] <= 98.01

    start += 600
    ledger.set_paper_limit(5)
    assert account(ledger, "split", t + 600_000)["current_split_budget"] == 4.9
    market = {**M, "slug": "small", "condition": "under-min", "start": start, "end": start + 300}
    t = (start - 10) * 1000
    ledger.process(market, books(t), [], None, t)
    ledger.process(market, books(start * 1000), [], None, start * 1000)
    skip = next(r for r in ledger.snapshot(start * 1000)["recent"] if r["slug"] == "small")
    assert skip["action"] == "SKIP" and "缩量后低于" in skip["reason"]


def test_prior_actual_buys_seed_calibration_once_without_changing_results(tmp_path):
    path = tmp_path / "old.sqlite"
    at = (START + 100) * 1000
    with closing(SplitLedger(path, start_ms=BOOT)) as ledger:
        ledger.process(M, books(at, bid=.33, ask=.35, depth=100), [], reference(at), at)
        ledger.settle(M["slug"], "Up", M["end"] * 1000)
        baseline = dict(ledger.db.execute("SELECT * FROM results").fetchone())
        with ledger.db:
            ledger.db.execute("DELETE FROM meta WHERE k IN ('direction_candidates_v1','calibration_from_start')")
            ledger.db.execute("DROP TABLE direction_candidates")
    for _ in range(2):
        with closing(SplitLedger(path, start_ms=M["end"] * 1000)) as ledger:
            assert dict(ledger.db.execute("SELECT * FROM results").fetchone()) == baseline
            [signal] = ledger.db.execute("SELECT * FROM direction_candidates").fetchall()
            assert (signal["slug"], signal["side"], signal["price_band"], signal["settled_ms"]) == (M["slug"], "Up", 1, M["end"] * 1000)
            item = account(ledger, "direction", M["end"] * 1000)
            assert item["calibration_from_start"] >= M["end"] and item["calibration_settled"] == 0


def test_reupgrade_recovers_rollback_buys_and_shadow_outcomes_from_settled_ledgers(tmp_path):
    path = tmp_path / "rollback.sqlite"
    at = (START + 100) * 1000
    later = {**M, "slug": "later", "condition": "later", "start": START+300, "end": START+600}
    with closing(SplitLedger(path, start_ms=BOOT)) as ledger:
        ledger.process(M, books(at, bid=.33, ask=.35, depth=100), [], reference(at), at)
        ledger.settle(M["slug"], "Up", M["end"]*1000)
        ledger.process(later, books(at), [], None, at)
        ledger.settle(later["slug"], "Down", later["end"]*1000)
        with ledger.db:
            # Old code leaves trades and official payouts, but never writes candidate labels.
            ledger.db.execute("INSERT OR REPLACE INTO meta VALUES('direction_candidates_v1','1')")
            ledger.db.execute("DELETE FROM direction_candidates WHERE slug=?", (M["slug"],))
            ledger.db.execute("INSERT INTO direction_candidates VALUES('later','Down',1,?,NULL)",
                              (later["start"]*1000+1000,))
        before = list(map(tuple, ledger.db.execute("SELECT * FROM results ORDER BY arm,slug")))
    for _ in range(2):
        with closing(SplitLedger(path, start_ms=later["end"]*1000+1000)) as ledger:
            assert list(map(tuple, ledger.db.execute("SELECT * FROM results ORDER BY arm,slug"))) == before
            candidates = list(map(tuple, ledger.db.execute(
                "SELECT slug,side,at_ms,settled_ms FROM direction_candidates ORDER BY slug")))
            assert candidates == [(M["slug"], "Up", at, M["end"]*1000),
                                  (later["slug"], "Down", later["start"]*1000+1000, later["end"]*1000)]


@pytest.mark.parametrize(("token", "outcome"), [("u", "Down"), ("d", "Up")])
def test_wallet_only_resume_obeys_receipt_budget_and_survives_restart(tmp_path, token, outcome):
    from polybot2other.split_ledger import WalletFollowLedger

    path = tmp_path / "wallet.sqlite"
    ms = START * 1000
    signal = {**event("fresh", ms + 100, side="SELL", token=token, px=.5, size=18),
              "observed_ms": ms + 200}
    tape = [{**event("earlier", ms - 1100, side="SELL", token=token, px=.5, size=18),
             "observed_ms": ms + 50}, signal, signal]
    with closing(WalletFollowLedger(path, start_ms=ms)) as obj:
        obj.set_paper_limit(6)
        obj.process(M, books(ms + 150, bid=.46, ask=.48, depth=50),
                    tape, ms + 210)
        snap = obj.snapshot(ms + 210)
        assert snap["fills"] == [] and [r["action"] for r in snap["recent"]] == ["SIGNAL"]
    with closing(WalletFollowLedger(path, start_ms=ms + 300)) as obj:
        obj.set_paper_limit(9)
        obj.process(M, books(ms + 400, bid=.46, ask=.48, depth=50), tape, ms + 400)
        obj.process(M, books(ms + 600, bid=.46, ask=.48, depth=50), tape, ms + 600)
        snap = obj.snapshot(ms + 600)
        assert snap["resumed_ms"] == ms and [a["id"] for a in snap["accounts"]] == ["copy"]
        [buy] = snap["fills"]
        assert buy["action"] == "BUY" and buy["side"] == outcome and buy["budget_usd"] == 6
        assert buy["fee"] > 0 and 5.99 < buy["amount"] <= 6 and buy["shares"] <= 18
        assert buy["observation_delay_ms"] == 100 and buy["delay_ms"] == 300
        assert obj.settle(M["slug"], outcome, M["end"] * 1000)
        assert not obj.settle(M["slug"], outcome, M["end"] * 1000 + 1)
        [a] = obj.snapshot(M["end"] * 1000)["accounts"]
        assert a["fills"] == 1 and a["settled_events"] == 1 and a["realized"] == round(buy["shares"] - buy["amount"], 6)


def test_wallet_net_flow_uses_asof_two_seconds_and_distinct_transactions():
    from polybot2other.split_ledger import wallet_flow
    at = START*1000+4000
    first = {**event("buy", at-1200, token="u", size=20, px=.45), "tx":"tx1"}
    second = {**event("sale", at-100, side="SELL", token="d", size=12, px=.52), "tx":"tx2"}
    future = event("future", at+1, side="SELL", token="u", size=1000)
    assert wallet_flow(M,[first,first],at)["reason"]
    assert wallet_flow(M,[first,{**second,"at_ms":at-1100}],at)["reason"]
    assert wallet_flow(M,[first,{**second,"tx":"tx1"}],at)["reason"]
    assert wallet_flow(M,[first,{**second,"observed_ms":at+1}],at)["reason"]
    flow = wallet_flow(M,[second,first,first,future],at)
    assert flow["side"] == "Up" and flow["up"] == 32_000_000 and not flow["reason"]
    assert flow["anchor"] == 480_000 and flow["quantity"] == 12_000_000
    other = event("opposite",at-50, side="SELL", token="u", size=20)
    assert wallet_flow(M,[first,second,other],at)["reason"]
    assert wallet_flow(M,[first,second,{**other,"size":12}],at)["reason"]


def test_cash_shortfall_tracks_one_executable_quote_through_official_settlement(tmp_path):
    from polybot2other.split_ledger import WalletFollowLedger
    now = START*1000+2500
    records = [event("one",now-2200,side="SELL",size=20,px=.5),
               event("two",now-1100,side="SELL",size=20,px=.5)]
    with closing(WalletFollowLedger(tmp_path/"paper.db", start_ms=BOOT)) as ledger:
        ledger.db.execute("UPDATE accounts SET cash=920 WHERE arm='copy'")
        ledger.db.commit()
        ledger.process(M,books(now,ask=.48,bid=.46,depth=50),records,now)
        ledger.process(M,books(now+100,ask=.48,bid=.46,depth=50),records,now+100)
        snap=ledger.snapshot(now+100)
        assert snap["accounts"][0]["cash"] == .00092 and not snap["fills"] and not snap["positions"]
        assert snap["net_flow"]["quotes"] == 1 and snap["net_flow"]["settled"] == 0
        assert "现金不足" in snap["recent"][0]["reason"] and ledger.unsettled() == [M]
        ledger.settle(M["slug"],"Down",M["end"]*1000)
        assert not ledger.settle(M["slug"],"Down",M["end"]*1000+200)
        done=ledger.snapshot(M["end"]*1000+200)
        assert done["net_flow"]["settled"] == 1 and done["net_flow"]["quote_pnl"] > 0
        assert not done["settlements"] and done["accounts"][0]["cash"] == .00092


def test_wallet_pending_requires_complete_tape_and_rechecks_reversal(tmp_path):
    from polybot2other.split_ledger import WalletFollowLedger
    now=START*1000+2500
    records=[event("one",now-2200,side="SELL",size=20,px=.5),
             event("two",now-1100,side="SELL",size=20,px=.5)]
    with closing(WalletFollowLedger(tmp_path/"pending.db", start_ms=BOOT)) as ledger:
        ledger.process(M,{},records,now)
        assert ledger.db.execute("SELECT count(*) FROM pending").fetchone()[0]==1
        ledger.process(M,books(now+50),None,now+50)
        assert not ledger.snapshot(now+50)["fills"]
        records.append(event("reversal",now+70,token="u",side="BUY",size=40,px=.49))
        ledger.process(M,books(now+90),records,now+90)
        assert ledger.db.execute("SELECT count(*) FROM pending").fetchone()[0]==0
        assert not ledger.snapshot(now+90)["fills"]


def test_promoting_wallet_preserves_old_book_and_only_settles_retired_positions(tmp_path):
    from polybot2other.split_ledger import WalletFollowLedger

    path = tmp_path / "split.sqlite"
    at = START * 1000
    with closing(SplitLedger(path, start_ms=BOOT)) as old:
        old.process(M, books(BOOT, depth=100), [], None, BOOT)
        old.process(M, books(at, bid=.2, ask=.3, depth=100), [], reference(at, 90), at)
        with old.db:
            old.db.execute("INSERT INTO accounts VALUES('copy',117531600)")
        assert old.db.execute("SELECT count(*) FROM holdings WHERE qty>0").fetchone()[0] >= 2
        prev = [tuple(r) for r in old.db.execute("SELECT * FROM holdings ORDER BY arm,side")]
        original_log = [tuple(r) for r in old.db.execute("SELECT * FROM log ORDER BY id")]
    with closing(WalletFollowLedger(path, start_ms=at + 1)) as obj:
        assert [tuple(r) for r in obj.db.execute("SELECT * FROM holdings ORDER BY arm,side")] == prev
        assert not obj.db.execute("SELECT 1 FROM orders").fetchone()
        new = {**M, "slug": "new", "condition": "C2", "start": START+300, "end": START+600}
        obj.process(new, books(at+100, depth=100), [], at+100)
        assert not obj.db.execute("SELECT 1 FROM holdings WHERE slug='new'").fetchone()
        before = obj.snapshot(at+100)
        assert before["accounts"][0]["cash"] == 117.5316 and before["positions"] == []
        assert before["fills"] == before["recent"] == before["settlements"] == []
        assert obj.unsettled() == [M]
        assert obj.settle(M["slug"], "Up", M["end"] * 1000)
        assert obj.snapshot(M["end"] * 1000)["accounts"] == before["accounts"]
        assert not obj.unsettled()
        assert [tuple(r) for r in obj.db.execute("SELECT * FROM log ORDER BY id LIMIT ?", (len(original_log),))] == original_log
