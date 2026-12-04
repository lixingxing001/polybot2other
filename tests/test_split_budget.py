from contextlib import closing
from decimal import Decimal
import json
import sqlite3

from polybot2other.split_ledger import SplitLedger, WalletFollowLedger


START = 1_800_000_000


def market(start):
    return {
        "slug": f"btc-updown-5m-{start}",
        "condition": str(start),
        "start": start,
        "end": start + 300,
        "up": f"{start}u",
        "down": f"{start}d",
    }


def book(m, ms):
    return {
        m[side]: {
            "source_ms": ms,
            "received_ms": ms,
            "fee_rate": 0.05,
            "tick": 0.01,
            "min_size": 5,
            "bids": [(0.46, 100)],
            "asks": [(0.48, 100)],
        }
        for side in ("up", "down")
    }


def test_old_database_and_future_market_budget_survive_restart(tmp_path):
    path = tmp_path / "ledger"
    m = market(START)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE markets(slug TEXT PRIMARY KEY,cond TEXT UNIQUE,start INTEGER,
                   end INTEGER,up TEXT,down TEXT,winner TEXT)""")
        db.execute(
            "INSERT INTO markets VALUES(?,?,?,?,?,?,NULL)",
            (m["slug"], m["condition"], m["start"], m["end"], m["up"], m["down"]),
        )
    now = (START - 60) * 1000
    with closing(SplitLedger(path, start_ms=now)) as ledger:
        assert ledger.snapshot(now)["settings"]["limit_usd"] == 10
        ledger.process(m, book(m, now), [], None, now)
        assert ledger.snapshot(now)["accounts"][0]["cash"] == 95
        new = market(START + 300)
        later = (START + 20) * 1000
        ledger.process(
            new, {}, None, None, later
        )  # Budget is locked even without a usable first book.
        ledger.set_paper_limit(Decimal("13.75"))
        ledger.process(new, book(new, later + 1), [], None, later + 1)
        assert {p["budget_usd"] for p in ledger.snapshot(later + 1)["positions"]} == {
            5,
            10,
        }
    with closing(SplitLedger(path, start_ms=later + 100)) as ledger:
        n = (new["start"] + 60) * 1000
        signal = {"samples": 100, "up_wins": 92, "reference_ms": n}
        ledger.process(new, book(new, n), [], signal, n)
        s = ledger.snapshot(n)
        [fill] = [r for r in s["recent"] if r["arm"] == "direction" and r["action"] == "BUY"]
        assert (
            s["settings"]["limit_usd"] == 13.75
            and 9.98 < fill["amount"] <= fill["budget_usd"] == 10
        )
        later_market = market(START + 600)
        at = (START + 400) * 1000
        ledger.process(later_market, book(later_market, at), [], None, at)
        locked = next(
            p
            for p in ledger.snapshot(at)["positions"]
            if p["slug"] == later_market["slug"]
        )
        assert locked["shares"] == locked["budget_usd"] == 13.75
        ledger.settle(new["slug"], "Up", new["end"] * 1000)
        assert all(
            r["budget_usd"] == 10
            for r in ledger.snapshot(new["end"] * 1000)["settlements"]
        )


def test_small_setting_must_still_meet_order_size(tmp_path):
    m = market(START)
    at = (START - 60) * 1000
    with closing(SplitLedger(tmp_path / "db", start_ms=at)) as ledger:
        ledger.set_paper_limit(0.01)
        ledger.process(m, book(m, at), [], None, at)
        active = START * 1000
        ledger.process(m, book(m, active), [], {"samples": 100, "up_wins": 95, "reference_ms": active}, active)
        s = ledger.snapshot(START * 1000)
        assert len(s["positions"]) == 0 and s["recent"][0]["budget_usd"] == 0.01
        assert "最低挂单" in s["recent"][0]["reason"]
        assert s["direction_decisions"][0]["action"] == "SKIP"
        assert "最低成交量" in s["direction_decisions"][0]["reason"]
        assert all(a["cash"] == 100 for a in s["accounts"])


def test_worker_loads_and_retains_last_valid_setting(tmp_path, monkeypatch):
    from polybot2other import split_paper

    now = [START * 1000 + 1000]
    path = tmp_path / "ledger"
    settings = tmp_path / "settings.json"
    monkeypatch.setattr(split_paper, "clock_ms", lambda: now[0])

    def scan(start, ms):
        m = market(start)
        return (
            m,
            book(m, ms),
            [],
            {"books_ms": ms, "wallet_ms": ms},
            [],
        )

    def start_worker(ledger):
        w = split_paper.SplitWorker(
            ledger, object(), started_ms=now[0], settings_path=settings
        )
        w.scan_market = scan
        return w

    with (
        closing(WalletFollowLedger(path, start_ms=now[0])) as ledger,
        closing(start_worker(ledger)) as w,
    ):
        assert w.step()["settings"]["limit_usd"] == 10
        settings.write_text(json.dumps({"limit_usd": 19.25}))
        now[0] += 1000
        s = w.step()
        assert s["settings"]["limit_usd"] == 19.25
        assert s["positions"] == [] and [a["id"] for a in s["accounts"]] == ["copy"]
        assert {r[0] for r in ledger.db.execute("SELECT amount FROM market_budgets")} == {10_000_000}
        settings.write_text("{")
        now[0] += 1000
        assert w.step()["settings"]["limit_usd"] == 19.25
    with (
        closing(WalletFollowLedger(path, start_ms=now[0])) as ledger,
        closing(start_worker(ledger)) as w,
    ):
        s = w.step()
        assert s["settings"]["limit_usd"] == 19.25 and any(
            "预算" in e for e in s["health"]["errors"]
        )
        settings.unlink()
        assert w.step()["settings"]["limit_usd"] == 10
