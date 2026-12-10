from contextlib import closing
import time

import pytest

from polybot2other import copy_accounts, copy_paper
from polybot2other.copy_accounts import CopyAccounts
from polybot2other.copy_ledger import CopyLedger
from polybot2other.copy_market import SCALE, WALLET
from polybot2other.copy_wallet_sync import HoldingCheck
from test_copy_live_worker import Broker, Rig
from test_tsamam_copy import START, ZERO_FEE, book, event, observe, portfolio

OTHER = "0x" + "53" * 20


def test_sources_size_and_sell_independently_on_the_same_wallet(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    manager = CopyAccounts(rig.runner)
    a = manager.member(WALLET).worker
    b = manager.remember(OTHER, "Other").worker
    rig.runner.control_token = "test-token"
    rig.runner.geo = {}
    monkeypatch.setattr(copy_accounts, "read_leader", lambda *args, **kw: {})
    rows = []
    for worker in (a, b):
        worker.broker = Broker(rig.clock)
        worker.clock = rig.clock
        worker._since = rig.clock()
        worker.payout_reader = lambda row: None
        worker.set_enabled(True, expected_revision=0)
    a.leader_reader = rig.source
    b.leader_reader = lambda: {**rig.source(), "wallet": OTHER, "recent": rows,
                               "source": {"cash": 4_000 * SCALE, "marked": 0, "at": rig.clock()}}
    rig.advance()
    rig.signal("same")
    rows.append(dict(rig.rows[0]))
    a.step()
    b.step()
    assert a.broker.prepared[0][1] == 4 * SCALE
    assert b.broker.prepared[0][1] == 2 * SCALE
    assert not b.broker.submits and manager.peer_pending(OTHER)
    assert manager.reservations(rig.clock())[0] == 4
    def fill(worker, qty, spent):
        worker.broker.result = {"terminal": True, "fills": [
            {"trade_id": "fill", "shares": qty, "notional": spent, "fee": 0}]}
        worker.step()
    fill(a, 8, 4)
    rig.cash = rig.free = 96
    rig.advance()
    assert b._funds()[0]["budget_basis"] == a._funds()[0]["budget_basis"] == 96 * SCALE
    b.step()
    assert b.broker.prepared[-1][1] == 1_920_000 and b.broker.submits
    fill(b, 4, 1.92)
    manager.wallet_sync.checked = ("wallet", time.time(), {
        "up": HoldingCheck(12 * SCALE, {WALLET: 8 * SCALE, OTHER: 4 * SCALE}, "")})
    view = manager.view(manager.member(OTHER), quotes=False)
    assert {(p["leader"], p["token"], p["qty"]) for p in view["all_positions"]} == {
        (WALLET, "up", 8 * SCALE), (OTHER, "up", 4 * SCALE)}
    assert {r["leader_name"] for r in view["all_history"]} == {"Other", "Tsamam"}

    rig.advance()
    rig.signal("sell-half", side="SELL", size=50, before=100)
    a.step()
    assert a.broker.prepared[-1][1] == 4 * SCALE
    fill(a, 4, 2)
    assert b.status()["positions"][0]["qty"] == 4 * SCALE
    assert len(b.broker.submits) == 1
    rig.free = 1
    rig.advance()
    rows.append({**rows[0], "key": "empty-wallet", "at": rig.clock()})
    b.step()
    assert len(b.broker.submits) == 1

    b.set_enabled(False, expected_revision=1)
    restarted = CopyAccounts(rig.runner)
    assert restarted.member(WALLET).worker.status()["orders_enabled"]
    assert not restarted.member(OTHER).worker.status()["orders_enabled"]
    assert restarted.remember(OTHER, "Other").worker.status()["filled_count"] == 1


def test_simulation_switches_future_signals_and_source_separate_from_real(tmp_path):
    path = tmp_path / "primary.sqlite3"
    manager = copy_paper.PaperAccounts(path)
    manager.register(OTHER, "Other")
    primary = CopyLedger(path)
    other = CopyLedger(manager.member(OTHER)[1])
    with closing(primary.db), closing(other.db):
        assert primary.get("paper_enabled") and not other.get("paper_enabled")
        assert primary.limits["initial"] == 1000 * SCALE
        assert other.limits["initial"] == 1000 * SCALE
        for ledger in (primary, other):
            ledger.portfolio(portfolio())
            observe(ledger, [event("history", at=-5)], 0)
            observe(ledger, [event("same", cash=1000)], 1)
            ledger.book("1", book(2), ZERO_FEE)
        source = CopyLedger.live_inputs(other.path, START + 2, wallet=OTHER)
        assert [r["key"] for r in source["recent"]] == ["same"]
        assert not manager.view(OTHER, START + 2, combined=False)["holdings"]
        with pytest.raises(ValueError):
            CopyLedger.live_inputs(other.path, START + 2, wallet=WALLET)
        other.set_enabled(True, 0, START + 2)
        observe(other, [event("late-delivery", at=2, cash=1000), event("after", at=3, cash=1000)], 3)
        other.book("1", book(4), ZERO_FEE)
        data = manager.view(OTHER, START + 4, combined=True)
        assert {r["leader"] for r in data["all_holdings"]} == {OTHER, WALLET}
        assert {r["leader_name"] for r in data["all_fills"]} == {"Tsamam", "Other"}
        assert all(r["filled"] == 0 for r in data["recent"] if r["key"] in ("late-delivery", "same"))
        assert next(r["filled"] for r in data["recent"] if r["key"] == "after") > 0
        observe(other, [event("waiting", at=5, token="2", cash=1000)], 5)
        other.set_enabled(False, 1, START + 6)
        other.book("2", book(7), ZERO_FEE)
        assert not other.db.execute("SELECT 1 FROM fills WHERE token='2'").fetchone()
        with pytest.raises(ValueError):
            other.set_enabled(True, 1, START + 7)
        reopened = copy_paper.PaperAccounts(path)
        reopened.register(OTHER, "Other")
        assert not reopened.view(OTHER, START + 7, combined=False)["paper_enabled"]
        assert reopened.view(WALLET, START + 7, combined=False)["paper_enabled"]


def test_account_lookup_requires_exact_unique_official_profile(monkeypatch):
    profiles = [{"name": "ManakeMega", "proxyWallet": OTHER}, {"name": "ManakeMega2", "proxyWallet": WALLET}]
    monkeypatch.setattr(copy_accounts, "public_json", lambda *a: {"profiles": profiles})
    assert copy_accounts.resolve_account("https://polymarket.com/@manakemega") == (OTHER, "ManakeMega")
    profiles.append({"name": "manakemega", "proxyWallet": WALLET})
    with pytest.raises(ValueError, match="唯一"):
        copy_accounts.resolve_account("@manakemega")
    with pytest.raises(ValueError):
        copy_accounts.resolve_account("https://elsewhere.invalid/@manakemega")
