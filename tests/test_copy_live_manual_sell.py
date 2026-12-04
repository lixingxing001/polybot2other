import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from test_copy_live_worker import Rig

from polybot2other.copy_market import SCALE


@pytest.fixture
def live(tmp_path):
    r = Rig(tmp_path)
    r.enable()
    r.advance()
    r.signal("owned")
    r.worker.step()
    r.fill(shares=10, notional=3, fee=0.02)
    r.advance()
    r.manual_prepares = []
    r.depth = 10 * SCALE
    r.price = 700_000

    def quote(pos):
        qty = min(pos["qty"], r.depth)
        gross = r.price * qty // SCALE
        fee = gross // 100
        net = gross - fee
        basis = pos["basis"] * qty // pos["qty"]
        return {
            "token": pos["token"],
            "position_qty": pos["qty"],
            "position_basis": pos["basis"],
            "qty": qty,
            "basis": basis,
            "gross": gross,
            "fee": fee,
            "net": net,
            "pnl": net - basis,
            "limit_price": r.price,
            "quoted_at": r.clock(),
            "expires_at": r.clock() + 20,
        }

    def prepare(pos, approved):
        fresh = quote(pos)
        r.manual_prepares.append(approved)
        return SimpleNamespace(external_id="manual" + str(len(r.manual_prepares))), {
            "condition": pos["cond"],
            "token": pos["token"],
            "action": "SELL",
            "limit": r.price / SCALE,
            "amount_micro": fresh["qty"],
            "gross": fresh["gross"],
            "net": fresh["net"],
            "fee": fresh["fee"],
            "expires_at": r.clock() + 3,
        }

    r.broker.preview_manual_sell = quote
    r.broker.prepare_manual_sell = prepare
    return r


def test_off_manual_preview_partial_sell_retries_and_confirmed_pnl(live):
    r = live
    r.worker.set_enabled(False, expected_revision=1)
    r.depth = 6 * SCALE
    quote = r.worker.manual_sell_preview("up")
    assert quote["held_qty"] == 10 * SCALE and quote["qty"] == 6 * SCALE and quote["net"] == 4_158_000
    assert quote["basis"] == 1_812_000 and quote["pnl"] == 2_346_000
    assert r.broker.submits == ["hash1"] and not r.manual_prepares
    other = r.worker.manual_sell_preview("up")
    quote_id = quote["quote_id"]
    r.broker.unknown = True
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(r.worker.manual_sell_confirm, [quote_id] * 5))
    assert all(item["state"] == "UNKNOWN" for item in results)
    assert r.broker.submits == ["hash1", "manual1"] and len(r.manual_prepares) == 1
    r.worker = r.make_worker()
    assert r.worker.manual_sell_confirm(quote_id) == results[0]
    with pytest.raises(ValueError, match="失效"):
        r.worker.manual_sell_confirm(other["quote_id"])
    r.fill(shares=4, notional=2.8, fee=0.02)
    final = r.worker.manual_sell_confirm(quote_id)
    assert final["state"] == "FILLED" and final["qty"] == 4 * SCALE and final["net"] == 2_780_000
    status = r.worker.status()
    assert final == status["last_manual_sell"] and not status["orders_enabled"]
    assert status["positions"][0]["qty"] == 6 * SCALE and status["open_basis"] == 1_812_000
    assert status["realized_pnl"] == 1_572_000 and len(r.manual_prepares) == 1


@pytest.mark.parametrize(
    "problem",
    [
        "realized",
        "balance",
        "no_position",
        "not_held",
        "unresolved",
        "wallet",
        "unowned_lock",
        "geo",
        "stop",
        "expired",
        "price",
        "net",
        "qty",
    ],
)
def test_stale_or_unauthorized_sell_cannot_post(live, problem):
    r = live
    quote_id = r.worker.manual_sell_preview("up")["quote_id"]
    if problem in ("realized", "balance", "no_position"):
        with r.worker.ledger.connection(write=True) as db:
            if problem == "realized":  # A round trip back to identical qty and basis.
                db.execute(
                    """INSERT INTO orders(external_id,action,token_id,created_at,updated_at,state,amount,limit_price,context)
                              VALUES('later-fill','BUY','up',?,?,'FILLED',1,0.5,'{}')""",
                    (r.clock(), r.clock()),
                )
            elif problem == "balance":
                db.execute("UPDATE positions SET qty=qty-100 WHERE token='up'")
            else:
                db.execute("UPDATE positions SET qty=0,basis=0,payout=0 WHERE token='up'")
    elif problem == "not_held":
        with pytest.raises(ValueError):
            r.worker.manual_sell_preview("other")
        return
    elif problem == "unresolved":
        r.advance()
        r.signal("auto-sell", side="SELL", before=10, size=3)
        r.worker.step()
        assert r.worker.status()["pending_count"] == 1
    elif problem == "wallet":
        r.runner.exchange.identity = "moved"
    elif problem == "unowned_lock":
        r.runner.process_lock.locked = False
    elif problem == "geo":
        r.runner._access_block = lambda **kw: "交易地区不可用"
    elif problem == "stop":
        r.worker._stop.set()
    elif problem == "expired":
        r.advance(21)
    elif problem == "price":
        r.price = 690_000
    elif problem == "qty":
        r.depth = 4 * SCALE
    else:
        base = r.broker.prepare_manual_sell

        def higher_fee(pos, approved):
            prepared, context = base(pos, approved)
            context["fee"] += 1
            context["net"] -= 1
            return prepared, context

        r.broker.prepare_manual_sell = higher_fee
    before = list(r.broker.submits)
    with pytest.raises(ValueError):
        r.worker.manual_sell_confirm(quote_id)
    assert r.broker.submits == before
    assert r.worker.status()["last_manual_sell"] is None


def test_no_fill_no_resubmission_and_old_buy_not_resurrected_after_manual_exit(live):
    r = live
    q = r.worker.manual_sell_preview("up")["quote_id"]
    r.worker.manual_sell_confirm(q)
    r.broker.result = {"terminal": True, "fills": [], "no_fill": True}
    r.worker.step()
    assert r.worker.manual_sell_confirm(q)["state"] == "UNFILLED"
    assert r.worker.status()["open_basis"] == 3_020_000
    q = r.worker.manual_sell_preview("up")["quote_id"]
    r.advance()
    r.signal("previous-intent")
    r.worker.manual_sell_confirm(q)
    r.fill(shares=10, notional=7, fee=0.05)
    r.worker.step()  # Old signal reported after manual confirmation cannot buy back the position.
    assert r.broker.submits == ["hash1", "manual1", "manual2"]
    r.advance()
    r.signal("future-buy")
    r.worker.step()
    assert len(r.broker.submits) == 4 and r.broker.prepared[-1][0]["key"] == "future-buy"


def test_preparation_failure_is_sanitized_and_retry_after_unknown_is_read_only(live):
    r = live
    q = r.worker.manual_sell_preview("up")["quote_id"]

    def broken(*_):
        raise ConnectionError("untrusted SDK error secret=trade-credentials")

    r.broker.prepare_manual_sell = broken
    with pytest.raises(ValueError) as exc:
        r.worker.manual_sell_confirm(q)
    assert "secret" not in str(exc.value) and r.broker.submits == ["hash1"]


def test_worker_step_concurrent_with_manual_post_cannot_sell_twice(live):
    r = live
    q = r.worker.manual_sell_preview("up")["quote_id"]
    before = threading.Event()
    resume = threading.Event()
    original = r.broker.prepare_manual_sell

    def pause(pos, approved):
        before.set()
        assert resume.wait(3)
        return original(pos, approved)

    r.broker.prepare_manual_sell = pause
    r.broker.result = {"terminal": False}
    r.signal("opposing-auto", side="SELL", size=10, before=10)
    with ThreadPoolExecutor(max_workers=3) as pool:
        submit = pool.submit(r.worker.manual_sell_confirm, q)
        assert before.wait(3)
        auto = pool.submit(r.worker.step)
        retry = pool.submit(r.worker.manual_sell_confirm, q)
        resume.set()
        assert submit.result()["state"] == "PENDING"
        auto.result()
        assert retry.result()["state"] == "PENDING"
    assert r.broker.submits == ["hash1", "manual1"]
