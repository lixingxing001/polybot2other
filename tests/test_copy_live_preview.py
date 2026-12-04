from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from polybot2other import copy_live
from polybot2other.copy_market import SCALE, STRATEGY, WALLET


def test_live_marks_use_same_outcome_fresh_best_bid_and_confirmed_basis(monkeypatch):
    exchange = SimpleNamespace(http=Mock(), settings=SimpleNamespace(clob_url="https://clob.example"))
    positions = [dict(token=t, cond="0xc", qty=8*SCALE, basis=4*SCALE)
                 for t in ("1", "2", "3", "4", "5")]
    now_ms = 2_000_000
    monkeypatch.setattr(copy_live.time, "time_ns", lambda:now_ms*1_000_000)
    book = dict(asset_id="1", market="0xc", timestamp=str(now_ms-1000), tick_size=".01",
                min_order_size="5", bids=[{"price":".49","size":"30"},{"price":".60","size":"2"}], asks=[])
    exchange.http.post.return_value.json.return_value = [
        book, {**book, "asset_id":"2", "market":"0xwrong"},
        {**book, "asset_id":"3", "timestamp":str(now_ms-30_001)},
        {**book, "asset_id":"4", "bids":[]}, {**book, "asset_id":"10"}]
    copy_live.mark_positions(exchange, positions)
    assert positions[0]["floating_pnl"] == 800_000 and positions[0]["mark_price"] == 600_000
    assert positions[0]["mark_at"] == 1999
    assert all(p["floating_pnl"] is None for p in positions[1:])
    exchange.http.post.assert_called_once_with("https://clob.example/books",
                                               json=[{"token_id":p["token"]} for p in positions], timeout=2)


def inputs():
    now = 1000
    runner = SimpleNamespace(_lock=RLock(), geo={"ready": True, "checked_at": now, "blocked": False},
                             wallet={"ready": True, "balance": 500, "checked_at": now,
                                     "address_masked": "test", "currency": "pUSD"},
                             open_orders_at=now, available_cash=lambda: 500)
    leader = {"strategy": STRATEGY, "wallet": WALLET, "mode": "PAPER_ONLY",
              "source": {"at": now, "cash": 2000*SCALE, "marked": 30000*SCALE},
              "account": {"cash": 1000*SCALE}, "recent": [{
                  "key": "new", "at": now-1, "seen_ms": now*1000, "side": "BUY",
                  "notional": 100*SCALE, "title": "A", "outcome": "Yes"}]}
    return runner, leader, now


def test_copy_preview_scales_real_cash_and_never_orders():
    runner, leader, now = inputs()
    data = copy_live.snapshot(runner, leader, now)
    assert data["orders_enabled"] is False and data["mode"] == "LIVE_PREVIEW"
    assert data["capital_ceiling"] == data["budget_basis"] == 100*SCALE
    assert data["available"] == 80*SCALE and data["latest_buy"]["target"] == 250_000
    leader["recent"][0]["notional"] *= 1000
    assert copy_live.snapshot(runner, leader, now)["latest_buy"]["target"] == 10*SCALE
    runner.available_cash = lambda: 20.25
    assert copy_live.snapshot(runner, leader, now)["latest_buy"]["target"] == 250_000
    runner.wallet["balance"] = .749725
    runner.available_cash = lambda: .749725
    assert copy_live.snapshot(runner, leader, now)["available"] == 599780


def test_realized_loss_reduces_sizing_base_and_open_positions_use_remaining_caps():
    runner, leader, now = inputs()
    leader["recent"][0].update(cond="condition", grp="event", notional=100_000*SCALE)
    execution = {"realized_pnl": -20*SCALE, "exposure": {"open_cost": 7*SCALE, "open_buy_reserved": 0,
                 "markets": {"condition": 7*SCALE}, "groups": {"event": 7*SCALE}}}
    data = copy_live.snapshot(runner, leader, now, execution=execution)
    assert data["budget_basis"] == 80*SCALE and data["limits"]["reserve"] == 16*SCALE
    assert data["available"] == 57*SCALE and data["latest_buy"]["target"] == SCALE


@pytest.mark.parametrize("missing", ["wallet", "orders", "leader", "wrong_address", "zero", "paper_only"])
def test_copy_preview_has_no_paper_fallback(missing):
    runner, leader, now = inputs()
    if missing == "wallet":
        runner.wallet["checked_at"] -= 26
    elif missing == "orders":
        runner.open_orders_at -= 26
    elif missing == "leader":
        leader["source"]["at"] -= 121
    elif missing == "wrong_address":
        leader["wallet"] = "other"
    elif missing == "zero":
        leader["source"].update(cash=0, marked=0)
    else:
        runner.wallet["ready"] = False
    data = copy_live.snapshot(runner, leader, now)
    assert data["latest_buy"] is None and data["reason"] and "per_hundred" not in data
