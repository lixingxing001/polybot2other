from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

import pytest

from polybot2other.copy_ledger import CopyLedger, SCALE
from polybot2other.copy_market import fee_for

MS = 1_800_000_000_000
TOKEN = "17"
FEE = (Decimal(".05"), 1)


def book(ms, *, bid=700_000, qty=20 * SCALE):
    return {"bids": [(bid, qty)], "asks": [(900_000, 100 * SCALE)], "minimum": 5 * SCALE,
            "tick": 1_000, "source_ms": ms, "received_ms": ms}


@pytest.fixture
def paper(tmp_path):
    ledger = CopyLedger(tmp_path / "copy.sqlite", init=True)
    with ledger.transaction():
        ledger.db.execute("""INSERT INTO assets(token,cond,title,slug,outcome,grp,leader)
            VALUES('17','cond','BTC?','btc','Yes','BTC',1000000000)""")
        ledger.position_fill(TOKEN, "BUY", 30 * SCALE, 3 * SCALE)
    yield ledger
    ledger.db.close()


def confirm(ledger, ms=MS + 1000):
    quote = ledger.manual_sell_preview(TOKEN, book(MS), FEE, MS)
    return ledger.manual_sell_confirm(quote["quote_id"], book(ms), FEE, ms)


def test_manual_paper_partial_quote_fresh_better_fill_and_settlement(paper):
    paper._consume_depth(TOKEN, "SELL", 700_000, 5 * SCALE)
    quote = paper.manual_sell_preview(TOKEN, book(MS), FEE, MS)
    assert quote["qty"] == 15 * SCALE
    assert quote["held_qty"] == 30 * SCALE and quote["basis"] == 1_500_000
    snap = paper.snapshot(paper.path, MS // 1000)
    assert snap["account"]["cash"] == 997 * SCALE and not snap["fills"]
    assert snap["holdings"][0]["token"] == TOKEN and snap["last_manual_sell"] is None

    updated = book(MS + 1000, bid=710_000)
    receipt = paper.manual_sell_confirm(quote["quote_id"], updated, FEE, MS + 1000)
    fee = fee_for(15 * SCALE, 710_000, FEE)
    assert receipt["fee"] == fee and receipt["net"] == 10_650_000 - fee
    assert receipt["state"] == "FILLED" and receipt["pnl"] == 9_150_000 - fee
    # The receipt survives a restart and remains available when the book is unavailable.
    reopened = CopyLedger(paper.path)
    try:
        assert reopened.manual_sell_target(quote["quote_id"], MS + 30_000) == {"receipt": receipt}
        assert reopened.manual_sell_confirm(quote["quote_id"], None, None, MS + 30_000) == receipt
    finally:
        reopened.db.close()
    snap = paper.snapshot(paper.path, MS // 1000)
    assert snap["account"]["cash"] == 997 * SCALE + receipt["net"]
    assert snap["holdings"][0]["basis"] == 1_500_000 and snap["holdings"][0]["shares"] == 15 * SCALE
    assert snap["fills"][0]["side"] == "MANUAL_SELL" and snap["fills"][0]["pnl"] == receipt["pnl"]
    assert snap["last_manual_sell"] == receipt
    # Only five shares at 71c are left for either the automatic matcher or another manual order.
    assert paper.manual_sell_preview(TOKEN, updated, FEE, MS + 1100)["qty"] == 5 * SCALE
    paper.settle(TOKEN, SCALE, MS + 2000)
    snap = paper.snapshot(paper.path, MS // 1000 + 2)
    assert not snap["holdings"] and snap["account"]["realized"] == receipt["pnl"] + 13_500_000


@pytest.mark.parametrize("change", ["lower_bid", "less_depth", "higher_fee", "expired", "old_book",
                                    "same_timestamp_conflict", "reordered", "no_bids", "settled"])
def test_confirm_rejects_adverse_terms_or_stale_data(paper, change):
    quote = paper.manual_sell_preview(TOKEN, book(MS), FEE, MS)
    now, fee = MS + 2000, FEE
    fresh = book(now)
    if change == "lower_bid":
        fresh = book(now, bid=690_000)
    elif change == "less_depth":
        fresh = book(now, qty=12 * SCALE)
    elif change == "higher_fee":
        fee = (Decimal(".06"), 1)
    elif change == "expired":
        now = MS + 20_000
    elif change == "old_book":
        fresh["source_ms"] = now - 60_001
    elif change == "same_timestamp_conflict":
        fresh = book(MS, bid=720_000)
    elif change == "reordered":
        paper.book(TOKEN, book(now + 1000), None)
    elif change == "no_bids":
        fresh["bids"] = []
    elif change == "settled":
        paper.settle(TOKEN, 0, now - 1)
    before = paper.snapshot(paper.path, now // 1000)
    with pytest.raises(ValueError):
        paper.manual_sell_confirm(quote["quote_id"], fresh, fee, now)
    after = paper.snapshot(paper.path, now // 1000)
    assert (before["account"], before["fills"]) == (after["account"], after["fills"])
    assert after["last_manual_sell"] is None


def test_confirm_is_exactly_once_under_concurrent_requests_and_quotes(paper):
    ids = [paper.manual_sell_preview(TOKEN, book(MS), FEE, MS)["quote_id"] for _ in range(2)]
    gate = Barrier(2)

    def retry():
        db = CopyLedger(paper.path)
        try:
            gate.wait(timeout=5)
            return db.manual_sell_confirm(ids[0], book(MS + 1), FEE, MS + 1)
        finally:
            db.db.close()

    with ThreadPoolExecutor(2) as pool:
        a, b = [f.result() for f in [pool.submit(retry), pool.submit(retry)]]
    assert a == b
    with pytest.raises(ValueError, match="持仓已变化"):
        paper.manual_sell_confirm(ids[1], book(MS + 5), FEE, MS + 5)
    assert paper.db.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 1


def test_manual_exit_cancels_old_intents_and_only_follows_new_source_trades(paper):
    now = MS // 1000
    source = {"at": now, "cash": 10_000 * SCALE, "marked": 0}

    def event(key, side, at):
        return {"key": key, "token": TOKEN, "cond": "cond", "tx": key, "side": side,
                "at": at, "size": 50 * SCALE, "price": 700_000, "notional": 35 * SCALE,
                "title": "BTC?", "slug": "btc", "outcome": "Yes", "grp": "BTC"}

    with paper.transaction():
        paper.record(event("before_buy", "BUY", now - 4), source, now - 60, MS)
        paper.record(event("before_sell", "SELL", now - 3), source, now - 60, MS)
        paper.allocate()
    assert paper.db.execute("SELECT COUNT(*) FROM signals WHERE state='WAIT'").fetchone()[0] == 2
    confirm(paper)
    with paper.transaction():
        paper.record(event("delayed", "BUY", now), source, now - 60, MS + 2000)
        paper.record(event("fresh", "BUY", now + 3), source, now - 60, MS + 3500)
        paper.allocate()
    rows = {r["key"]: r for r in paper.db.execute("SELECT * FROM signals")}
    assert all(rows[k]["remaining"] == 0 and rows[k]["state"] == "DONE" for k in ("before_buy", "before_sell"))
    assert rows["delayed"]["state"] == "SKIP" and rows["delayed"]["leader_before"] is not None
    assert rows["fresh"]["state"] == "WAIT" and rows["fresh"]["remaining"] > 0


def test_confirm_rechecks_market_identity_and_deadline_within_write_lock(paper):
    quote = paper.manual_sell_preview(TOKEN, book(MS), FEE, lambda: MS)
    fresh = book(MS + 1)
    fresh["verified_market"] = (TOKEN, "another", "btc", "Yes")
    with pytest.raises(ValueError, match="合约或方向"):
        paper.manual_sell_confirm(quote["quote_id"], fresh, FEE, lambda: MS + 1)
    fresh["verified_market"] = (TOKEN, "cond", "btc", "Yes")
    fresh["market_end_ms"] = MS + 2
    with pytest.raises(ValueError, match="市场已截止"):
        paper.manual_sell_confirm(quote["quote_id"], fresh, FEE, lambda: MS + 2)
    with pytest.raises(ValueError, match="过期"):
        paper.manual_sell_confirm(quote["quote_id"], fresh, FEE, lambda: MS + 20_000)
    assert not paper.snapshot(paper.path, MS // 1000)["fills"]
