import sqlite3
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from polybot2other import copy_market
from polybot2other.copy_ledger import MICRO_TTL, SCALE, SCHEMA, CopyLedger
from polybot2other.copy_market import fee_for, risk_group, signals, units

START = 1_790_000_000
ZERO_FEE = (Decimal(0), 1)


def event(
    i, *, token="1", cond=None, group="BTC·看跌", cash=100, price=0.05, side="BUY", at=1
):
    return {
        "key": str(i),
        "token": token,
        "cond": cond or token,
        "tx": "tx",
        "side": side,
        "at": START + at,
        "size": units(Decimal(str(cash)) / Decimal(str(price))),
        "price": units(price),
        "notional": units(cash),
        "title": "Bitcoin dip?",
        "slug": "bitcoin-dip",
        "outcome": "Yes",
        "grp": group,
    }


def portfolio(at=0, positions=None):
    return {
        "started": START + at,
        "at": START + at,
        "cash": units(70000),
        "marked": units(10000),
        "positions": positions or [],
    }


@pytest.fixture
def ledger(tmp_path):
    obj = CopyLedger(tmp_path / "paper.sqlite3", init=True)
    obj.portfolio(portfolio())
    obj.observe([event("old", at=-3)], START * 1000)
    yield obj
    obj.db.close()


def signal(db, key):
    return db.db.execute("SELECT * FROM signals WHERE key=?", (str(key),)).fetchone()


def test_live_input_preserves_source_order_and_pre_sale_shares_independent_of_paper(ledger):
    buys = [event(str(i)) for i in range(85)]
    sell = event("sell", side="SELL", at=2, cash=50)
    ledger.observe(buys + [sell], (START+3)*1000)
    data = CopyLedger.live_inputs(ledger.path, START+3)
    assert [s["key"] for s in data["recent"]] == [s["key"] for s in buys + [sell]]
    assert data["recent"][-1]["leader_before"] == sum(s["size"] for s in buys)
    assert data["recent"][-1]["cond"] == sell["cond"]
    assert not {"filled", "wanted", "planned", "state"} & data["recent"][-1].keys()
    assert CopyLedger.live_inputs(ledger.path, START+100)["recent"] == []


def book(sec=2, px=0.05, shown=2000, bid=0.049, timestamp=None):
    return {
        "asks": [(units(px), units(shown))],
        "bids": [(units(bid), units(shown))],
        "minimum": units(5),
        "tick": units(0.001),
        "received_ms": (START + sec) * 1000,
        "source_ms": (START + (timestamp or sec)) * 1000,
    }


def observe(db, rows, sec=1):
    db.observe(rows, (START + sec) * 1000)


def test_bootstrap_historical_reference_and_restart(ledger):
    assert signal(ledger, "old")["state"] == "HISTORY"
    assert ledger.snapshot(ledger.path, START)["account"]["cash"] == units(1000)
    r = event("dup")
    observe(ledger, [r, r])
    ledger.book("1", book(), ZERO_FEE)
    obj = CopyLedger(ledger.path)
    try:
        observe(obj, [r], 3)
        obj.book("1", book(3), ZERO_FEE)
        s = obj.snapshot(ledger.path, START + 3)
        assert s["counts"]["executions"] == 1 and s["counts"]["tracked"] == 1
        assert s["holdings"][0]["shares"] == units(20) and s["account"][
            "cash"
        ] == units(999)
    finally:
        obj.db.close()


def test_legacy_account_funded_once_with_positions_and_pending_orders(tmp_path):
    path = tmp_path / "old.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO wallet VALUES(1,?)", (units(100),))
        conn.commit()
    old = CopyLedger(path)
    try:
        old.portfolio(dict(portfolio(), cash=units(7000), marked=units(1000)))
        observe(old, [event("history", at=-10)], 0)
        observe(old, [event("held"), event("loss", token="2"), event("waiting", token="3")])
        old.book("1", book(), ZERO_FEE)
        old.book("2", book(), ZERO_FEE)
        old.settle("2", 0, (START + 3) * 1000)
        before = old.snapshot(path, START + 3)
        assert before["account"]["realized"] == -units(1)
        assert before["account"]["basis"] == before["account"]["reserved"] == units(1)
        assert before["rules"]["initial"] == units(100)
    finally:
        old.db.close()

    for _ in range(2):
        upgraded = CopyLedger(path, init=True)
        try:
            after = upgraded.snapshot(path, START + 3)
            for key in ("history", "fills", "recent", "holdings", "counts", "start"):
                assert after[key] == before[key]
            for key in ("cash", "equity"):
                assert after["account"][key] - before["account"][key] == units(900)
            for key in ("realized", "reserved", "basis"):
                assert after["account"][key] == before["account"][key]
            assert after["account"]["equity"] - after["rules"]["initial"] == (
                before["account"]["equity"] - before["rules"]["initial"]
            )
            assert after["rules"]["initial"] == units(1000)
        finally:
            upgraded.db.close()
    worker = CopyLedger(path)
    try:
        observe(worker, [event("new", token="4", at=4)], 4)
        assert signal(worker, "new")["planned"] == units(10)
        assert signal(worker, "waiting")["planned"] == units(1)
    finally:
        worker.db.close()


def test_principal_adjusts_only_cash_and_survives_restart_with_existing_workers(ledger):
    observe(ledger, [event("hold"), event("loss", token="2"), event("wait", token="3")])
    for token in ("1", "2"):
        ledger.book(token, book(), ZERO_FEE)
    ledger.settle("2", 0, (START + 3) * 1000)
    before = ledger.snapshot(ledger.path, START + 3)
    assert before["account"]["realized"] < 0 and before["account"]["reserved"] > 0
    settings = CopyLedger(ledger.path)
    with closing(settings.db):
        for new, version in [(1500, 0), (500, 1)]:
            receipt = settings.set_principal(units(new), version, START + 4)
            assert settings.set_principal(units(new), version, START + 5) == receipt
            assert receipt["paper_revision"] == version + 1
            with closing(CopyLedger(ledger.path, init=True).db):
                after = ledger.snapshot(ledger.path, START + 5)
            assert ledger.limits["initial"] == after["rules"]["initial"] == units(new)
            assert after["account"]["cash"] - before["account"]["cash"] == (new - 1000) * SCALE
            assert after["account"]["equity"] - before["account"]["equity"] == (new - 1000) * SCALE
            for key in ("realized", "basis", "reserved"):
                assert after["account"][key] == before["account"][key]
            for key in ("holdings", "fills", "history", "recent", "counts", "paper_enabled", "paper_enabled_at"):
                assert after[key] == before[key]
        with pytest.raises(ValueError, match="已经更新"):
            settings.set_principal(units(2000), 0, START + 6)
        with pytest.raises(ValueError, match="模拟现金不足"):
            settings.set_principal(1, 2, START + 6)
        with pytest.raises(ValueError, match="待买金额"):
            settings.set_principal(units(5), 2, START + 6)
        assert settings.snapshot(ledger.path, START + 5) == after
    # 另一条启动在调资之前的采集连接也立即按新比例分配。
    observe(ledger, [event("new", token="4", cash=1000, at=7)], 7)
    assert signal(ledger, "new")["planned"] == units(5)
    assert ledger.db.execute("SELECT count(*) FROM paper_principal_changes").fetchone()[0] == 2


def test_concurrent_principal_edits_credit_once(ledger):
    def edit(amount):
        writer = CopyLedger(ledger.path)
        with closing(writer.db):
            try:
                return writer.set_principal(units(amount), 0, START + 1)["principal"]
            except ValueError:
                return None
    with ThreadPoolExecutor(max_workers=3) as pool:
        responses = list(pool.map(edit, [1250, 1500, 1250]))
    accepted = {p for p in responses if p is not None}
    assert len(accepted) == 1
    final = ledger.snapshot(ledger.path, START + 2)
    assert final["rules"]["initial"] == final["account"]["cash"] == accepted.pop()
    assert final["account"]["realized"] == 0 and final["paper_revision"] == 1
    assert ledger.db.execute("SELECT count(*) FROM paper_principal_changes").fetchone()[0] == 1


def test_late_or_unpriced_events_do_not_execute(ledger):
    observe(ledger, [event("late")], 100)
    assert signal(ledger, "late")["state"] == "SKIP"
    observe(ledger, [event("stale_equity", at=150)], 151)
    assert "估值过期" in signal(ledger, "stale_equity")["reason"]


def test_simultaneous_allocations_and_cash_floor(ledger):
    rows = [
        event(i, token=str(i), cash=50000, group="BTC·看跌" if i < 5 else str(i))
        for i in range(14)
    ]
    observe(ledger, rows)
    amounts = [signal(ledger, i)["remaining"] for i in range(14)]
    assert (
        sum(amounts) == units(800)
        and sum(amounts[:5]) <= units(250)
        and max(amounts) <= units(100)
    )
    assert max(amounts[:5]) - min(amounts[:5]) <= 1
    assert all(n > 0 for n in amounts)
    for r in rows:
        ledger.book(r["token"], book(), ZERO_FEE)
    d = ledger.snapshot(ledger.path, START + 2)
    assert d["account"]["cash"] >= units(200) and d["account"]["available"] <= 1
    assert d["account"]["realized"] == 0


def test_per_market_both_outcomes_share_limit(ledger):
    observe(
        ledger,
        [
            event(1, token="1", cond="shared", cash=30000),
            event(2, token="2", cond="shared", cash=30000, group="BTC·看涨"),
        ],
    )
    assert signal(ledger, 1)["remaining"] == signal(ledger, 2)["remaining"] == units(50)


def test_micro_signals_pool_with_fresh_eligible_fill(ledger):
    observe(ledger, [event(i, cash=10) for i in (1, 2)])
    ledger.book("1", book(), ZERO_FEE)
    assert "小额累计" in signal(ledger, 1)["reason"]
    ledger.portfolio(portfolio(300))
    observe(ledger, [event(3, at=300, cash=10)], 300)
    ledger.book("1", book(301), ZERO_FEE)
    d = ledger.snapshot(ledger.path, START + 301)
    assert d["counts"]["executions"] == 1 and d["counts"]["matched"] == 3
    assert d["account"]["basis"] == units(0.30)
    observe(ledger, [event(4, at=302, cash=2)], 302)
    ledger.book("1", book(303), ZERO_FEE)
    ledger.book("1", book(START % 50 + 500), ZERO_FEE)
    assert signal(ledger, 4)["filled"] == 0
    ledger.expire(START + MICRO_TTL + 500)
    assert signal(ledger, 4)["remaining"] == 0


def test_freshness_price_minimum_and_consumed_depth(ledger):
    observe(ledger, [event(1, cash=1000)])
    ledger.book("1", book(2, px=0.06), ZERO_FEE)
    assert "偏离" in signal(ledger, 1)["reason"]
    ledger.book("1", book(2, shown=20, timestamp=-90), ZERO_FEE)
    assert not ledger.holdings()
    ledger.book("1", book(3, shown=20), ZERO_FEE)
    ledger.book("1", book(4, shown=20), ZERO_FEE)
    assert ledger.holdings()[0]["shares"] == units(20)
    ledger.book("1", book(6, shown=40), ZERO_FEE)
    assert ledger.holdings()[0]["shares"] == units(40)
    ledger.book("1", book(7, shown=41), ZERO_FEE)
    assert ledger.holdings()[0]["shares"] == units(40)


def test_sell_fraction_baseline_partial_and_closed_market(ledger):
    observe(ledger, [event(1, cash=200)])
    ledger.book("1", book(), ZERO_FEE)
    observe(ledger, [event(2, side="SELL", at=3, cash=50)], 3)
    assert signal(ledger, 2)["planned"] == units(10)
    ledger.book("1", book(4, bid=0.05), ZERO_FEE)
    assert ledger.holdings()[0]["shares"] == units(30)
    ledger.settle("1", 0, (START + 30) * 1000)
    ledger.settle("1", 0, (START + 31) * 1000)
    s = ledger.snapshot(ledger.path, START + 31)
    assert not s["holdings"] and s["account"]["cash"] == units(998.5)
    assert s["account"]["realized"] == -units(1.5)
    assert len(s["fills"]) == 3


def test_sale_including_leaders_preexisting_holdings(tmp_path):
    db = CopyLedger(tmp_path / "a.sqlite", init=True)
    try:
        db.portfolio(
            portfolio(positions=[{"token": "1", "qty": units(1000), "at": START - 10}])
        )
        observe(db, [event(0, at=-10)])
        observe(db, [event(1, cash=50)])
        db.book("1", book(), ZERO_FEE)
        observe(db, [event(2, side="SELL", at=3, cash=50)], 3)
        assert signal(db, 2)["planned"] == units(5)
    finally:
        db.db.close()


def test_buys_pending_are_reduced_by_source_sale(ledger):
    observe(ledger, [event(1, cash=100)])
    observe(ledger, [event(2, cash=50, side="SELL", at=2)], 2)
    assert signal(ledger, 1)["remaining"] == units(0.5)
    assert signal(ledger, 2)["state"] == "SKIP"
    observe(ledger, [event(3, cash=50, side="SELL", at=3)], 3)
    assert signal(ledger, 1)["remaining"] == 0


def test_fee_and_source_identity(ledger):
    f = (Decimal(".01"), 1)
    assert fee_for(units(100), units(0.5), f) == units(0.25)
    observe(ledger, [event(1, cash=1000)])
    ledger.book("1", book(), f)
    r = signal(ledger, 1)
    assert r["fees"] > 0 and r["gross"] + r["fees"] <= units(10)
    base = {
        "size": 2,
        "price": 0.1,
        "token_id": "1",
        "condition_id": "0x" + "1" * 64,
        "transaction_hash": "0x" + "2" * 64,
        "type": "TRADE",
        "side": "BUY",
        "timestamp": START,
        "title": "BTC dip?",
        "slug": "a",
        "outcome": "Yes",
    }
    a = signals([base, base, dict(base, token_id="2")])
    assert len({r["key"] for r in a}) == 3
    assert risk_group("Will Bitcoin be above X?", "No", "", "a") == "BTC·看跌"
    assert risk_group("Will Ethereum dip to 500?", "No", "", "b") == "ETH·看涨"


def test_cursor_completion_before_accept_and_wallet_validation(monkeypatch):
    row = {"proxy_wallet": copy_market.WALLET}
    calls = []

    def read(url, p):
        calls.append(dict(p))
        return {
            "data": [row],
            "pagination": {"has_more": len(calls) == 1, "next_cursor": "c"},
        }

    monkeypatch.setattr(copy_market, "public_json", read)
    assert len(copy_market.pages("activity", {"start": START})) == 2
    assert calls[1]["cursor"] == "c"
    row["proxy_wallet"] = "different"
    with pytest.raises(ValueError):
        copy_market.pages("activity", {})


def test_resolved_non_yes_no_and_unresolved_market(monkeypatch):
    row = {
        "conditionId": "aa",
        "clobTokenIds": ["1", "2"],
        "outcomes": ["Up", "Down"],
        "outcomePrices": ["1", "0"],
        "closed": True,
        "umaResolutionStatus": "pending",
    }
    monkeypatch.setattr(copy_market, "public_json", lambda *a: row)
    m = {"cond": "aa", "token": "2", "outcome": "Down", "slug": "m"}
    f = copy_market.CopyFeed()
    assert f.payout(m) is None
    row["umaResolutionStatus"] = "resolved"
    assert f.payout(m) == 0
    assert f.payout(dict(m, token="1", outcome="Up")) == SCALE


@pytest.mark.parametrize("reply,expected", [(0, 0), (SCALE, SCALE), (420000, 420000)])
def test_v2_settlement_uses_finalized_position_manager_payout(monkeypatch, reply, expected):
    cond = "0x01b51f6c56895aed3c891c3402eb67aa58000000000000000000000000000000"
    ids = [str(int(cond, 16) + i) for i in range(2)]
    row = dict(version="v2", conditionId=cond, slug="m", positionIds=ids, clobTokenIds=["1", "2"],
               outcomes=["Yes", "No"], closed=False, resolutionStatus="active")
    monkeypatch.setattr(copy_market, "public_json", lambda *args: row)
    calls = []
    def rpc(url, method, params):
        calls.append((method, params))
        return "0x89" if method == "eth_chainId" else f"0x{reply:064x}"
    monkeypatch.setattr(copy_market, "rpc", rpc)
    market = dict(cond=cond, token=ids[1], outcome="No", slug="m")
    feed = copy_market.CopyFeed()
    assert feed.payout(market) is None and not calls
    row.update(closed=True, resolutionStatus="resolved")
    assert feed.payout(market) == expected
    call, block = calls[-1][1]
    assert block == "finalized" and call["to"] == copy_market.POSITION_MANAGER
    assert call["data"] == "0x4c619e4c" + f"{int(ids[1]):064x}{SCALE:064x}"
    with pytest.raises(ValueError):
        feed.payout(dict(market, token="2"))
    row["positionIds"] = ids[::-1]
    with pytest.raises(ValueError):
        feed.payout(dict(market, outcome="Yes"))


@pytest.mark.parametrize("invalid", ["0x", "0x1", "0x" + "f" * 64, None])
def test_v2_rpc_failure_or_invalid_amount_never_settles(monkeypatch, invalid):
    def rpc(url, method, params):
        if method == "eth_chainId":
            return "0x89"
        if url == copy_market.RPCS[0]:
            raise KeyError("result")  # 未决市场的合约回退，JSON-RPC 只返回 error。
        return invalid
    monkeypatch.setattr(copy_market, "rpc", rpc)
    with pytest.raises(ValueError, match="尚待核实"):
        copy_market.v2_payout("1")


def test_fractional_v2_payout_is_credited_once(ledger):
    observe(ledger, [event(1)])
    ledger.book("1", book(), ZERO_FEE)
    # 20 份含费成本 1 美元，每份兑付 0.42 美元。
    for moment in (30, 31):
        ledger.settle("1", 420_000, (START + moment) * 1000)
    snapshot = ledger.snapshot(ledger.path, START + 31)
    assert snapshot["account"]["cash"] == units(1007.4)
    assert snapshot["account"]["realized"] == units(7.4) and not snapshot["holdings"]


@pytest.mark.parametrize("row", [
    {"version": "v3", "clobTokenIds": ["1", "2"]},
    {"version": "v2", "clobTokenIds": ["1", "2"]},
    {"version": "v2", "positionIds": ["2", 2]},
    {"version": "v2", "positionIds": [1.2, "2"]},
    {"version": "v2", "positionIds": [2**256, "2"]},
    {"positionIds": ["3", "4"], "clobTokenIds": ["1", "2"]},
])
def test_invalid_identifiers_cannot_select_another_position(row):
    with pytest.raises(ValueError):
        copy_market.copy_outcome_tokens(row)


def test_quote_state_rolls_back_on_failed_fill(ledger):
    observe(ledger, [event(1)])
    ledger.db.execute("""CREATE TRIGGER reject_insert BEFORE INSERT ON fills
        BEGIN SELECT RAISE(ABORT,'test'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        ledger.book("1", book(), ZERO_FEE)
    assert ledger.db.execute("SELECT cash FROM wallet").fetchone()[0] == units(1000)
    assert signal(ledger, 1)["filled"] == 0 and not ledger.holdings()


def test_portfolio_already_reflecting_sale_does_not_double_reduce(ledger):
    observe(ledger, [event(1, cash=200)])
    ledger.book("1", book(), ZERO_FEE)
    source_after_sale = {"token": "1", "qty": units(3000), "at": START + 3}
    ledger.portfolio(portfolio(4, [source_after_sale]))
    observe(ledger, [event(2, side="SELL", at=3, cash=50)], 5)
    assert signal(ledger, 2)["planned"] == units(10)
    leader = ledger.db.execute("SELECT leader FROM assets WHERE token='1'").fetchone()[
        0
    ]
    assert leader == units(3000)


def test_winning_official_settlement_releases_cost_and_credits_once(ledger):
    observe(ledger, [event(1, cash=100)])
    ledger.book("1", book(), ZERO_FEE)
    ledger.settle("1", SCALE, (START + 130) * 1000)
    ledger.settle("1", SCALE, (START + 131) * 1000)
    result = ledger.snapshot(ledger.path, START + 131)
    assert result["account"]["equity"] == units(1019)
    assert result["account"]["realized"] == units(19)
    assert result["account"]["available"] == units(800)
    assert len(result["fills"]) == 2


def test_quote_predating_observation_cannot_fill_or_activate_old_pool(ledger):
    observe(ledger, [event("older", cash=20)], 1)
    ledger.book("1", book(2), ZERO_FEE)
    observe(ledger, [event("new", at=55, cash=20)], 100)
    ledger.book("1", book(101, timestamp=99), ZERO_FEE)
    assert not ledger.holdings()
    assert "信号后" in signal(ledger, "new")["reason"]
    ledger.book("1", book(102), ZERO_FEE)
    assert ledger.holdings()[0]["shares"] == units(8)


def test_reordered_and_conflicting_quotes_cannot_reprice_or_refill(ledger):
    observe(ledger, [event("first", cash=1000)])
    ledger.book("1", book(4, shown=20), ZERO_FEE)
    # A late holding poll and conflicting data with the same source timestamp.
    ledger.book("1", book(5, shown=1, bid=0.03, timestamp=3), None)
    ledger.book("1", book(6, shown=1, bid=0.04, timestamp=4), None)
    ledger.book("1", book(7, shown=20, timestamp=4), ZERO_FEE)
    asset = ledger.holdings()[0]
    assert (asset["mark"], asset["mark_at"], asset["shares"]) == (
        units(.049), (START + 4) * 1000, units(20)
    )
    # A marking worker may receive the fresh book ahead of the matching worker.
    ledger.book("1", book(8, shown=40), None)
    ledger.book("1", book(9, shown=40, timestamp=8), ZERO_FEE)
    assert ledger.holdings()[0]["shares"] == units(40)


def test_fee_inclusive_buy_limit_filters_only_offside_source_fills(ledger):
    fee = (Decimal(".02"), 1)
    observe(ledger, [event("strict", price=.02), event("loose", price=.022)])
    ledger.book("1", book(px=.021, bid=.020), fee)
    assert signal(ledger, "strict")["filled"] == 0
    assert "含费买价偏离" in signal(ledger, "strict")["reason"]
    assert signal(ledger, "loose")["filled"] > 0
    ledger.book("1", book(3, px=.02, bid=.019), fee)
    filled = signal(ledger, "strict")
    assert filled["filled"] > 0
    assert (filled["gross"] + filled["fees"]) * SCALE <= filled["filled"] * units(.021)


def test_fee_inclusive_sell_limit_handles_partial_source_sale(ledger):
    fee = (Decimal(".02"), 1)
    observe(ledger, [event("buy", cash=200, price=.02)])
    ledger.book("1", book(px=.02, bid=.019), ZERO_FEE)
    observe(ledger, [event("sell", cash=100, price=.02, side="SELL", at=3)], 3)
    ledger.book("1", book(4, px=.020, bid=.019), fee)
    assert signal(ledger, "sell")["filled"] == 0
    assert "扣费后卖价偏离" in signal(ledger, "sell")["reason"]
    ledger.book("1", book(5, px=.021, bid=.020), fee)
    sell = signal(ledger, "sell")
    assert sell["filled"] == units(50)
    assert (sell["gross"] - sell["fees"]) * SCALE >= sell["filled"] * units(.019)


def test_existing_database_gains_quote_digest_without_losing_history(ledger):
    observe(ledger, [event("preserve")], 1)
    ledger.book("1", book(), ZERO_FEE)
    before = ledger.snapshot(ledger.path, START + 2)
    ledger.db.execute("ALTER TABLE assets DROP COLUMN book_digest")
    migrated = CopyLedger(ledger.path, init=True)
    try:
        migrated.book("1", book(3, bid=.035, timestamp=2), None)
        after = migrated.snapshot(ledger.path, START + 3)
        for field in ("account", "holdings", "recent", "fills"):
            assert before[field] == after[field]
    finally:
        migrated.db.close()
