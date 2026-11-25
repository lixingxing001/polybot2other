from datetime import UTC, datetime
from decimal import Decimal

import pytest

from polybot2other.tail_market import SCALE, PublicFeed
from polybot2other.tail_month_ledger import MonthLedger
from polybot2other.tail_month_market import (
    MonthlyFeed,
    month_period,
    monthly_ladder,
    screen_book,
    touch_windows,
)
from polybot2other.tail_month_paper import MonthlyRunner

NOW = int(datetime(2026, 11, 26, 17, tzinfo=UTC).timestamp())


def make_order(strike, now=NOW):
    r = {
        "strike": strike,
        "condition": f"c{strike}",
        "token": f"t{strike}",
        "slug": f"m{strike}",
        "hits": 20,
        "samples": 100,
        "prob": 0.20,
    }
    b = {
        "bids": [(50000, 10 * SCALE)],
        "asks": [(55000, 100 * SCALE)],
        "minimum": 5 * SCALE,
        "tick": 1000,
        "received_ms": now * 1000,
        "source_ms": now * 1000,
        "hash": "book",
    }
    screen_book(r, b)
    return r, b


def fixture_scan(now=NOW):
    pairs = [make_order(strike, now) for strike in (50000, 51000, 52000)]
    view = dict(**month_period(now), at=now, spot_at=now, hours=96, spot=58000, rows=[r for r, _ in pairs])
    return view, {r["token"]: b for r, b in pairs}


def test_touch_rules_and_windows():
    p = month_period(NOW)
    official_close = "2026-12-01T05:00:00Z"
    rule = (
        "Binance 1 minute BTC/USDT final Low equal to or lower from the creation of this market "
        "through 11:59 PM ET on the last day of November"
    )
    m = {
        "question": "Will Bitcoin dip to $50,000 in November?",
        "createdAt": "2026-11-03T20:15:00Z",
        "endDate": official_close,
        "acceptingOrders": True,
        "acceptingOrdersTimestamp": "2026-11-03T20:17:00Z",
        "description": rule,
        "conditionId": "0xc",
        "slug": "m",
        "outcomes": ["No", "Yes"],
        "clobTokenIds": ["2", "1"],
    }
    event = {
        "slug": p["event"],
        "endDate": official_close,
        "markets": [m, dict(m, description="At the close")],
    }
    rows, unsupported = monthly_ladder(event, p, NOW)
    assert unsupported == 1 and rows[0]["token"] == "1" and rows[0]["start"] > p["start"]
    calendar_rule = (
        "Any Binance 1 minute candle for BTC/USDT during the month specified in the title "
        "(from 00:00 AM ET on the first day to 11:59 PM ET on the last), "
        "has a final Low price equal to or lower than the price specified."
    )
    calendar_event = dict(event, markets=[dict(m, description=calendar_rule)])
    rows, unsupported = monthly_ladder(calendar_event, p, NOW)
    assert unsupported == 0 and rows[0]["start"] == p["start"]
    assert p["end"] == int(datetime(2026, 12, 1, 5, tzinfo=UTC).timestamp())
    hist = [(i * 3600, x, 100) for i, x in enumerate([95, 90, 50, 80, 70])]
    assert touch_windows(hist, 2) == [0.7, 0.5]
    assert touch_windows(hist, 0) == []
    candidate, book = make_order(50000)
    candidate.update(prob=0.08, hits=8)
    screen_book(candidate, book)
    assert not candidate["eligible"]  # .08 clears the bid by 3pp, but not the ask.


def test_listing_partial_hour_avoids_touches_before_creation(monkeypatch):
    feed = MonthlyFeed()
    monkeypatch.setattr(
        "polybot2other.tail_month_market.bars",
        lambda *args: [(t * 60, 1 if t < 30 else 9, 10) for t in range(60)],
    )
    assert feed.elapsed_low(30 * 60, 3660, [(0, 1, 10)], [(3600, 8, 10)]) == 8


def test_atomic_budget_replay_fills_and_exits(tmp_path):
    path = tmp_path / "monthly.db"
    ledger = MonthLedger(path)
    view, books = fixture_scan()
    ledger.record_scan(view, books, NOW * 1000)
    ledger.close()
    ledger = MonthLedger(path)
    ledger.record_scan(view, books, NOW * 1000 + 300)
    s = MonthLedger.snapshot(path, NOW)
    assert len(s["positions"]) == 4 and s["coverage"]["baskets"] == 1
    for arm in ("single", "split"):
        legs = [p for p in s["positions"] if p["arm"] == arm]
        assert sum(p["budget"] for p in legs) == 5 * SCALE
    assert len({a["reserve"] for a in s["accounts"] if a["arm"] == "single"}) == 1
    shared = [r for r in ledger.db.execute("SELECT * FROM rounds WHERE strike=50000")]
    trade = {
        "side": "SELL",
        "token_id": "t50000",
        "condition_id": "c50000",
        "price": 0.05,
        "transaction_hash": "0x1",
        "timestamp": NOW + 5,
        "size": 60,
    }
    for row in shared:
        arm = row["day"].split("/")[1]
        ledger.observe_prints(row["day"], [trade, trade], NOW + 6, paper_book=arm + "/")
        ledger.observe_prints(row["day"], [trade], NOW + 1220, paper_book=arm + "/")
        final = ledger.db.execute("SELECT * FROM rounds WHERE day=?", (row["day"],)).fetchone()
        assert final["filled"] == min(final["target"], 50 * SCALE)
        b = dict(
            books["t50000"],
            bids=[(120000, 200 * SCALE)],
            source_ms=(NOW + 1230) * 1000,
            received_ms=(NOW + 1230) * 1000,
        )
        ledger.position_book(final, b, (Decimal("0.02"), 1))
        b.update(source_ms=b["source_ms"] + 2000, received_ms=b["received_ms"] + 2000)
        final = ledger.db.execute("SELECT * FROM rounds WHERE day=?", (row["day"],)).fetchone()
        ledger.position_book(final, b, (Decimal("0.02"), 1))
        official = {
            "slug": final["slug"],
            "conditionId": final["condition_id"],
            "outcomes": ["No", "Yes"],
            "clobTokenIds": ["opposite", final["token"]],
            "closed": True,
            "umaResolutionStatus": "resolved",
            "outcomePrices": [0, 1],
        }
        receipt = PublicFeed.resolution_record(official, final, "Yes")
        ledger.settle(final, receipt, NOW + 1300, early_resolution=True)
        ledger.settle(final, receipt, NOW + 1301, early_resolution=True)
    ledger.mark_drawdowns(NOW + 1300)
    s = ledger.snapshot(path, NOW + 1300)
    assert s["coverage"]["filled_baskets"] == s["coverage"]["months_with_settlements"] == 1
    for a in s["accounts"]:
        assert a["entries"] == a["settled"] == 1
        if a["key"] == "recover":
            assert a["fees"] > 0
        else:
            assert a["fees"] == 0
        assert a["equity"] == pytest.approx(a["initial"] + a["realized"])
    amounts = [a["realized"] for a in s["accounts"] if a["arm"] == "single"]
    assert amounts[0] > amounts[1] > 0
    ledger.close()


def test_stale_book_or_duplicate_day_cannot_leave_only_one_arm(tmp_path):
    l = MonthLedger(tmp_path / "ledger.db")
    view, books = fixture_scan()
    books["t52000"]["source_ms"] -= 62_000
    l.record_scan(view, books, NOW * 1000)
    assert not l.db.execute("SELECT * FROM rounds").fetchall()
    for off in (900, 1800):
        v, b = fixture_scan(NOW + off)
        l.record_scan(v, b, (NOW + off) * 1000)
    assert l.db.execute("SELECT count(*) FROM baskets").fetchone()[0] == 1
    assert l.db.execute("SELECT count(*) FROM scans").fetchone()[0] == 3
    l.close()


def test_runner_enters_and_closes_on_official_touch_before_month_end(tmp_path, monkeypatch):
    clock = [NOW]
    view, books = fixture_scan()

    class Feed(MonthlyFeed):
        def scan_month(self, db, period, now):
            return view

        def book(self, market):
            return books[market["token"]]

        def trades(self, row):
            return [
                {
                    "side": "SELL",
                    "token_id": row["token"],
                    "condition_id": row["condition_id"],
                    "price": 0.05,
                    "size": 200,
                    "transaction_hash": "t" + row["token"],
                    "timestamp": NOW + 5,
                }
            ]

        def fee(self, row):
            return Decimal(0), 1

    def official(url):
        strike = url.rsplit("/m", 1)[1]
        return {
            "slug": "m" + strike,
            "conditionId": "c" + strike,
            "clobTokenIds": ["t" + strike, "opposite"],
            "outcomes": ["Yes", "No"],
            "outcomePrices": ["1", "0"],
            "closed": True,
            "umaResolutionStatus": "resolved",
            "closedTime": datetime.fromtimestamp(NOW + 45, UTC).isoformat(),
            "acceptingOrders": False,
        }

    monkeypatch.setattr("polybot2other.tail_month_paper.time.time", lambda: clock[0])
    monkeypatch.setattr("polybot2other.tail_month_paper.time.time_ns", lambda: clock[0] * 10**9)
    monkeypatch.setattr("polybot2other.tail_month_paper.public_json", official)
    ledger = MonthLedger(tmp_path / "db")
    runner = MonthlyRunner(ledger, Feed())
    runner.tick(NOW)
    clock[0] += 60
    runner.tick(clock[0])
    status = ledger.snapshot(ledger.path, clock[0])
    assert status["coverage"] == {
        "scans": 1,
        "baskets": 1,
        "filled_baskets": 1,
        "months_with_settlements": 1,
    }
    assert all(p["payout"] == SCALE for p in status["positions"])
    assert all(a["realized"] > 0 for a in status["accounts"])
    assert status["months"][0]["month"] == "2026-11"
    ledger.close()
