import threading
from types import SimpleNamespace

import pytest

from polybot2other.copy_ledger import FOLLOW_SECS, MICRO_TTL
from polybot2other.copy_live_broker import CopyWait
from polybot2other.copy_live_worker import CopyLiveWorker
from polybot2other.copy_market import SCALE, STRATEGY, WALLET


class SimClock:
    now = 1_800_000_000

    def __call__(self):
        return self.now


class Broker:
    def __init__(self, clock):
        self.clock = clock
        self.prepared = []
        self.submits = []
        self.unknown = False
        self.result = {}
        self.minimum = 0
        self.uplift = False
        self.caps = []

    def prepare(self, signal, amount, *, first_buy_cap_micro=None):
        self.prepared.append((signal.copy(), amount))
        self.caps.append(first_buy_cap_micro)
        lifted = self.uplift and amount < self.minimum <= (first_buy_cap_micro or 0)
        if lifted:
            amount = self.minimum
        if amount < self.minimum:
            raise CopyWait("小额累计", dust=True)
        order = SimpleNamespace(external_id=f"hash{len(self.prepared)}")
        return order, {
            "limit": 0.5,
            "amount_micro": amount,
            "first_buy_uplift": lifted,
            "expires_at": self.clock() + 2,
        }

    def submit(self, order):
        self.submits.append(order.external_id)
        if self.unknown:
            raise TimeoutError()
        return {"accepted": True, "external_id": order.external_id}

    def reconcile(self, order, context):
        return self.result


class Rig:
    def __init__(self, path):
        self.clock = SimClock()
        self.rows = []
        self.runner = SimpleNamespace(
            path=path,
            exchange=SimpleNamespace(identity="wallet"),
            process_lock=SimpleNamespace(locked=True),
            _stop=threading.Event(),
            _lock=threading.RLock(),
            _order_lock=threading.RLock(),
            _access_block=lambda **kwargs: None,
        )
        self.free = 100
        self.cash = 100
        self.runner.available_cash = lambda: self.free
        self.portfolio = 2_000 * SCALE
        self.broker = Broker(self.clock)
        self.payout = None
        self.worker = self.make_worker()
        self.advance(0)

    def make_worker(self):
        return CopyLiveWorker(
            self.runner,
            self.source,
            clock=self.clock,
            broker=self.broker,
            payout_reader=lambda row: self.payout,
        )

    def advance(self, seconds=1):
        self.clock.now += seconds
        self.runner.wallet = {"balance": self.cash, "checked_at": self.clock(), "ready": True}
        self.runner.open_orders_at = self.clock()

    def source(self):
        return {
            "mode": "PAPER_ONLY",
            "strategy": STRATEGY,
            "wallet": WALLET,
            "last_poll": self.clock(),
            "recent": self.rows,
            "source": {"cash": self.portfolio, "marked": 0, "at": self.clock()},
        }

    def signal(
        self, key, *, token="up", cond="btc", grp="group", side="BUY", size=100, notional=100, before=0
    ):
        self.rows.append(
            {
                "key": key,
                "token": token,
                "cond": cond,
                "grp": grp,
                "side": side,
                "size": size * SCALE,
                "notional": notional * SCALE,
                "leader_before": before * SCALE,
                "at": self.clock(),
                "seen_ms": self.clock() * 1000,
                "price": 500_000,
                "slug": "market",
                "title": "Market",
                "outcome": "Up",
            }
        )

    def enable(self):
        self.worker.set_enabled(True, expected_revision=self.worker.status()["revision"])

    def fill(self, shares=6, notional=3, fee=0.02):
        self.broker.result = {
            "terminal": True,
            "fills": [{"trade_id": "polygon:confirmed", "shares": shares, "notional": notional, "fee": fee}],
        }
        self.worker.step()


def test_off_revision_source_boundary_and_unknown_receipts(tmp_path):
    r = Rig(tmp_path)
    r.signal("prior")
    r.worker.step()
    assert not r.broker.prepared
    assert r.worker.status()["orders_enabled"] is False
    r.enable()
    with pytest.raises(ValueError):
        r.worker.set_enabled(False, expected_revision=0)
    r.advance()
    r.worker.step()
    assert not r.broker.submits
    r.signal("new")
    r.broker.unknown = True
    r.worker.step()
    assert r.broker.submits == ["hash1"]
    assert r.broker.prepared[0][1] == 4 * SCALE  # 100 * (100-20) / 2,000
    assert r.worker.status()["pending_count"] == 1
    assert r.worker.status()["exposure"]["open_buy_reserved"] == 4 * SCALE
    assert r.worker.reservations(r.clock()) == (4, {"hash1"})
    r.worker.set_enabled(False, expected_revision=1)
    r.advance()
    r.signal("while_off")
    r.worker = r.make_worker()
    r.worker.step()
    assert r.worker.status()["pending_count"] == 1 and r.broker.submits == ["hash1"]
    r.fill()
    r.worker.step()
    assert r.worker.status()["filled_count"] == 1
    assert r.worker.status()["exposure"] == {
        "open_cost": 3_020_000,
        "open_buy_reserved": 0,
        "waiting_buy_reserved": 0,
        "markets": {"btc": 3_020_000},
        "groups": {"group": 3_020_000},
    }
    assert r.worker.reservations(r.clock() - 1) == (3.02, {"hash1"})
    assert r.worker.reservations(r.clock() + 1) == (0, set())
    r.broker.unknown = False
    r.enable()
    r.worker.step()
    assert r.broker.submits == ["hash1"]
    assert r.worker.status()["positions"][0]["qty"] == 6 * SCALE


def test_sell_only_followed_holdings_and_book_actual_fee_basis(tmp_path):
    r = Rig(tmp_path)
    r.enable()
    r.advance()
    r.signal("own")
    r.worker.step()
    r.fill()
    r.advance()
    r.signal("foreign-sell", token="foreign", side="SELL", size=10, before=10)
    r.signal("close-half", side="SELL", size=50, before=100)
    r.worker.step()
    assert r.broker.prepared[-1][0]["side"] == "SELL"
    assert r.broker.prepared[-1][1] == 3 * SCALE
    r.fill(shares=3, notional=2.1, fee=0.01)
    s = r.worker.status()
    assert s["open_basis"] == 1_510_000 and s["realized_pnl"] == 580_000
    r.payout = SCALE
    r.advance(31)
    r.worker.step()
    assert r.worker.status()["positions"] == []
    assert r.worker.status()["settled_claim_value"] == 3 * SCALE
    assert r.worker.status()["realized_pnl"] == 2_070_000


def test_dust_waits_for_timely_new_signal_and_explicit_rearming(tmp_path):
    r = Rig(tmp_path)
    r.broker.minimum = 5 * SCALE
    r.enable()
    r.advance()
    r.signal("small")
    r.worker.step()
    assert not r.broker.submits
    r.advance(FOLLOW_SECS + 1)
    r.worker.step()
    assert not r.broker.submits
    r.signal("also_small")
    r.worker.step()
    assert r.broker.prepared[-1][1] == 8 * SCALE and r.broker.submits == ["hash2"]


def restart_worker(rig, monkeypatch):
    rig.worker = rig.make_worker()
    # Exercise the real start path and its first tick with a deterministic broker.
    monkeypatch.setattr(rig.worker, "_loop", rig.worker.step)
    rig.worker.start()
    rig.worker._thread.join(timeout=2)
    assert not rig.worker._thread.is_alive()


@pytest.mark.parametrize("side,combined", [("BUY", 8_000_000), ("SELL", 6_400_000)])
def test_restart_keeps_allocations_until_a_new_matching_fill(tmp_path, monkeypatch, side, combined):
    r = Rig(tmp_path)
    r.enable()
    r.advance()
    if side == "SELL":
        r.signal("opening")
        r.worker.step()
        r.fill(shares=10)
        r.advance()
    r.broker.minimum = 5 * SCALE
    r.signal("small", side=side, size=40, before=100)
    r.worker.step()
    previous_submits = list(r.broker.submits)
    previous_status = r.worker.status()
    r.broker.minimum = 0  # Even a tradable quote cannot wake a pre-restart fill.
    r.advance()
    restart_worker(r, monkeypatch)
    with r.worker.ledger.connection() as db:
        row = db.execute("SELECT state, allocation, dust FROM signals WHERE key='small'").fetchone()
        assert tuple(row) == ("WAIT", 4 * SCALE, 1)
    assert r.worker.status()["positions"] == previous_status["positions"]
    assert r.worker.status()["revision"] == previous_status["revision"]
    r.advance()
    r.signal("unrelated", token="other", side="SELL", size=10, before=10)
    r.worker.step()
    assert r.broker.submits == previous_submits
    r.broker.minimum = 5 * SCALE
    r.advance()
    r.signal("next", side=side, size=40, before=100)
    r.worker.step()
    assert r.broker.prepared[-1][1] == combined
    assert len(r.broker.submits) == len(previous_submits) + 1
    r.worker.step()
    assert len(r.broker.submits) == len(previous_submits) + 1
    with r.worker.ledger.connection() as db:
        rows = db.execute("SELECT state,order_hash FROM signals WHERE key IN ('small','next')").fetchall()
        assert [tuple(row) for row in rows] == [("SUBMITTED", r.broker.submits[-1])] * 2


@pytest.mark.parametrize("disable,expected", [(True, "STOPPED"), (False, "EXPIRED")])
def test_restart_respects_switch_and_original_accumulation_expiry(tmp_path, monkeypatch, disable, expected):
    r = Rig(tmp_path)
    r.enable()
    r.advance()
    r.broker.minimum = 5 * SCALE
    r.signal("old")
    r.worker.step()
    if disable:
        r.worker.set_enabled(False, expected_revision=1)
        r.enable()
    r.advance(1 if disable else MICRO_TTL + 1)
    restart_worker(r, monkeypatch)
    r.advance()
    r.signal("fresh")
    r.worker.step()
    assert not r.broker.submits
    with r.worker.ledger.connection() as db:
        row = db.execute("SELECT state,allocation FROM signals WHERE key='old'").fetchone()
        assert tuple(row) == (expected, 0)


def test_concurrent_off_while_preparing_prevents_post(tmp_path):
    r = Rig(tmp_path)
    r.enable()
    r.advance()
    r.signal("never-post")
    preparing = threading.Event()
    resume = threading.Event()
    orig = r.broker.prepare

    def blocked(signal, amount, **kwargs):
        preparing.set()
        assert resume.wait(2)
        return orig(signal, amount, **kwargs)

    r.broker.prepare = blocked
    thread = threading.Thread(target=r.worker.step)
    thread.start()
    assert preparing.wait(2)
    r.worker.set_enabled(False, expected_revision=1)
    resume.set()
    thread.join(2)
    assert not thread.is_alive()
    assert not r.broker.submits
    assert r.worker.status()["order_count"] == 0


def test_preview_and_worker_share_real_wallet_limits_with_own_held_waiting_and_external_cash(tmp_path):
    from polybot2other.copy_live import snapshot

    r = Rig(tmp_path)
    r.runner.geo = {}
    r.cash = r.free = 200.869354
    r.enable()
    r.advance()
    with r.worker.ledger.connection(write=True) as db:
        db.execute("""INSERT INTO positions(token,cond,grp,slug,title,outcome,qty,basis,pnl)
                   VALUES('held','btc','group','market','Market','Up',1000000,2503020,-10000000)""")
    preview = snapshot(r.runner, r.source(), r.clock(), execution=r.worker.status())
    assert preview["budget_basis"] == r.worker._funds()[0]["budget_basis"] == 200_869_354
    assert preview["available"] == 158_192_464
    r.broker.minimum = 100*SCALE
    r.signal("waiting", notional=20)
    r.worker.step()
    allocation = r.worker.status()["exposure"]["waiting_buy_reserved"]
    assert allocation == 1_606_954
    r.free = 50
    r.advance()
    r.signal("another", token="another", cond="btc", grp="group", notional=2000)
    preview = snapshot(r.runner, r.source(), r.clock(), execution=r.worker.status())
    assert preview["available"] == preview["latest_buy"]["target"] == 9_826_130 - allocation
    r.worker.step()
    assert r.broker.prepared[-1][1] == preview["latest_buy"]["target"]
    assert not r.broker.submits


def test_wallet_free_cash_caps_and_stale_authority(tmp_path):
    r = Rig(tmp_path)
    r.enable()
    r.advance()
    r.free = 23
    r.signal("large", notional=20_000)
    r.worker.step()
    assert r.broker.prepared[-1][1] == 3 * SCALE  # $20 cash reserve, $77 reserved elsewhere
    r.runner.exchange.identity = "new-wallet"
    r.fill()
    assert not r.worker.status()["positions"]
    assert r.worker.status()["pending_count"] == 1
    r.worker.set_enabled(False, expected_revision=1)
    with pytest.raises(ValueError, match="钱包"):
        r.worker.set_enabled(True, expected_revision=2)


def test_first_buy_uplift_once_per_market_even_after_sell_and_restart(tmp_path):
    r = Rig(tmp_path)
    r.cash = 1200
    r.free = 1200
    r.broker.minimum = 5 * SCALE
    r.broker.uplift = True
    r.enable()
    r.advance()
    r.signal("dust", notional=1)
    r.worker.step()
    assert r.broker.prepared[0][1] == 480_000  # $1,200 cash, $960 deployable.
    assert r.broker.caps == [120 * SCALE]
    assert r.worker.status()["exposure"]["open_buy_reserved"] == 5 * SCALE
    r.fill(shares=10, notional=4.9, fee=0.1)
    r.advance()
    r.signal("sell-all", side="SELL", size=10, before=10)
    r.worker.step()
    r.fill(shares=10, notional=6, fee=0.1)
    assert r.worker.status()["open_basis"] == 0
    r.worker = r.make_worker()
    r.advance()
    r.signal("different-token-same-market", token="down", notional=1)
    r.worker.step()
    assert r.broker.caps[-1] is None and len(r.broker.submits) == 2


def test_subdollar_wallet_and_wallet_change_cannot_override_market_limit(tmp_path):
    r = Rig(tmp_path)
    r.cash = r.free = 0.75
    r.broker.uplift = True
    r.broker.minimum = 5 * SCALE
    r.enable()
    r.advance()
    r.signal("dust")
    r.worker.step()
    assert not r.broker.submits and r.broker.caps == [75_000]
    r.cash = r.free = 100
    r.advance()
    r.signal("new-dust")
    prepare = r.broker.prepare

    def after_size(signal, amount, **kwargs):
        order = prepare(signal, amount, **kwargs)
        r.cash = r.free = 0.75
        r.advance(0)
        return order

    r.broker.prepare = after_size
    r.worker.step()
    assert not r.broker.submits


def test_first_buy_uplift_preserves_other_wait_allocations(tmp_path):
    r = Rig(tmp_path)
    r.broker.minimum = 5 * SCALE
    r.broker.uplift = True
    r.free = 26
    r.enable()
    r.advance()
    # $26 free, $20 reserve => $6 left. Both ordinary orders reserve $2 in batch.
    r.signal("a", token="a", cond="a", notional=50)
    r.signal("b", token="b", cond="b", notional=50)
    r.worker.step()
    assert not r.broker.submits
    assert r.broker.caps == [4 * SCALE, 4 * SCALE]
    # When the same funding constraint clears, at most one order can be outstanding.
    r.free = 27
    threads = [threading.Thread(target=r.worker.step) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(r.broker.submits) == 1
    assert r.worker.status()["exposure"]["open_buy_reserved"] == 5 * SCALE


def test_realized_loss_already_reflected_in_verified_wallet_cash(tmp_path):
    r = Rig(tmp_path)
    r.cash = r.free = 2000
    r.enable()
    r.advance()
    r.signal("buy", notional=300)
    r.worker.step()
    r.fill(shares=20, notional=10, fee=0)
    r.payout = 0
    r.advance()
    r.worker.step()
    assert r.worker.status()["realized_pnl"] == -10 * SCALE
    r.cash = r.free = 1990
    r.advance()
    r.signal("next", token="other", cond="other", notional=100)
    r.worker.step()
    assert r.broker.prepared[-1][1] == 79_600_000
    assert r.broker.caps[-1] == 199 * SCALE


def test_regular_order_resize_after_wallet_change_during_preparation(tmp_path):
    r = Rig(tmp_path)
    r.enable()
    r.advance()
    r.signal("regular")
    prepare = r.broker.prepare

    def after_size(signal, amount, **kwargs):
        order = prepare(signal, amount, **kwargs)
        r.cash = r.free = 80
        r.advance(0)
        return order

    r.broker.prepare = after_size
    r.worker.step()
    assert not r.broker.submits
    r.worker.step()
    assert r.broker.prepared[-1][1] == 3_200_000
    assert r.worker.status()["exposure"]["open_buy_reserved"] == 3_200_000


def test_unavailable_market_is_isolated_and_conflicting_rejection_keeps_reservation(tmp_path):
    r = Rig(tmp_path)
    r.enable()
    r.advance()
    r.signal("unsupported-source", token="broken", cond="broken")
    r.signal("regular", token="ok", cond="ok")
    prepare = r.broker.prepare

    def per_market(signal, amount, **kwargs):
        if signal["token"] == "broken":
            raise ConnectionError("test network outage")
        return prepare(signal, amount, **kwargs)

    r.broker.prepare = per_market
    r.broker.submit = lambda order: {"rejected": True, "status": "MATCHED"}
    r.worker.step()
    assert r.broker.prepared[-1][0]["token"] == "ok"
    assert r.worker.status()["pending_count"] == 1
    assert r.worker.reservations(r.clock())[0] == 4
