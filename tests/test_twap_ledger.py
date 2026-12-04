import pytest

from polybot2other.twap_ledger import TwapLedger


START = 1_790_000_100
MS = START * 1000
MARKET = dict(slug=f"btc-updown-5m-{START}", start=START, end=START+300,
              condition="condition-btc", up="up", down="down", resolution_source="TWAP")


def books(t, *, up_bid=.45, up_ask=.50, up_size=25, down_ask=.58, source=None, rate=.04):
    def book(bid, ask, depth):
        return dict(bids=[(bid, depth)], asks=[(ask, 100)], source_ms=MS+(t if source is None else source),
                    received_ms=MS+t, tick=.01, min_size=5, fee_rate=rate)
    return {"up": book(up_bid, up_ask, up_size), "down": book(.40, down_ask, 100)}


@pytest.fixture
def db(tmp_path):
    ledger = TwapLedger(tmp_path / "twap.sqlite")
    yield ledger
    ledger.close()


def step(db, t, p=.65, market=MARKET, **kwargs):
    db.observe(market, books(t, **kwargs), dict(p_up=p, as_of_ms=MS+t, target_price=60000), MS+t)
    return db.snapshot(MS+t)


def test_opening_rate_counts_finished_observed_markets_once_and_only_confirmed_buys(db):
    step(db, 100)
    step(db, 1200)
    next_market = dict(MARKET, slug=f"btc-updown-5m-{START+300}", start=START+300, end=START+600)
    step(db, 300_100, market=next_market)  # pending only
    assert db.snapshot(MS+599_999)["participation"] == dict(observed_closed=1, entered_closed=1)
    assert db.snapshot(MS+600_000)["participation"] == dict(observed_closed=2, entered_closed=1)


def test_new_book_twice_fee_budget_single_entry_and_durable_pending_and_fills(tmp_path):
    path = tmp_path / "twap.sqlite"
    db = TwapLedger(path)
    first = step(db, 100)
    assert first["decisions"][0]["action"] == "BUY_PENDING" and not first["trades"]
    db.close()
    db = TwapLedger(path)
    assert not step(db, 1099)["trades"]
    assert not step(db, 1102, source=100)["trades"]
    # The stale source on the previous observation invalidated the out-of-order book.
    step(db, 1200)
    funded = step(db, 2300)
    fill, acc = funded["trades"][0], funded["account"]
    assert fill["intent_ms"] == MS+1200 and fill["source_ms"] == MS+2300
    assert fill["action"] == "BUY" and fill["side"] == "Up"
    assert fill["fee"] > 0 and 9.9 < fill["gross"] + fill["fee"] <= 10
    assert acc["cash"] + acc["basis"] == pytest.approx(1000)
    assert acc["realized"] == 0 and acc["unrealized"] < 0
    db.close()
    db = TwapLedger(path)
    try:
        assert step(db, 2300)["trades"] == funded["trades"]
        assert step(db, 3400)["account"]["entries"] == 1
    finally:
        db.close()


def test_partial_adverse_exit_consumed_depth_and_official_net_pnl(db):
    step(db, 100)
    entered = step(db, 1200)
    qty = entered["positions"][0]["shares"]
    assert qty > 5
    pending = step(db, 2600, p=.2, up_bid=.35, up_size=5)
    assert pending["decisions"][0]["action"] == "SELL_PENDING"
    sold = step(db, 3800, p=.2, up_bid=.35, up_size=5)
    fill = sold["trades"][0]
    assert fill["action"] == "SELL" and fill["shares"] == 5 and fill["pnl"] < 0
    assert sold["positions"][0]["shares"] == pytest.approx(qty-5)
    assert sold["positions"][0]["unrealized"] is None
    assert step(db, 5100, p=.2, up_bid=.35, up_size=5)["account"]["early_exits"] == 1
    assert step(db, 6400, p=.2, up_bid=.35, up_size=5)["account"]["early_exits"] == 1
    assert db.unresolved(MS+299999) == []
    assert db.unresolved(MS+300000) == [MARKET]
    db.settle(MARKET, "Down", MS+299999)
    db.settle(MARKET, None, MS+300000)
    assert db.snapshot(MS+300000)["positions"]
    with pytest.raises(ValueError):
        db.settle(dict(MARKET, up="wrong"), "Up", MS+300000)
    db.settle(MARKET, "Up", MS+300100)
    db.settle(MARKET, "Up", MS+301100)
    result = db.snapshot(MS+301100)
    a = result["account"]
    assert a["entries"] == a["early_exits"] == a["settlements"] == 1
    assert a["cash"] == a["equity"] == pytest.approx(1000 + a["realized"])
    assert a["realized"] == pytest.approx(sum(f["pnl"] or 0 for f in result["trades"]))
    assert a["fees"] == pytest.approx(sum(f["fee"] for f in result["trades"]))
    assert a["basis"] == 0 and result["positions"] == [] and db.unresolved(MS+320000) == []


def test_reprice_or_flip_at_confirmation_and_no_lookahead(db):
    step(db, 100)
    miss = step(db, 1400, up_ask=.52)
    assert not miss["trades"] and miss["decisions"][0]["action"] == "WAIT"
    step(db, 2600)
    flip = step(db, 3700, p=.1)
    assert not flip["trades"] and flip["decisions"][0]["side"] == "Down"
    fill = step(db, 4900, p=.1)["trades"][0]
    assert fill["side"] == "Down" and fill["intent_ms"] == MS+3700
    db.settle(MARKET, "Void", MS+300000)
    assert db.snapshot(MS+300000)["trades"][0]["price"] == .5


@pytest.mark.parametrize("model", [
    {"p_up":.8, "as_of_ms":MS+50000}, {"p_up":1.4,"as_of_ms":MS+5000},
    {"p_up":.8, "as_of_ms":MS}, {"p_up":float("nan"), "as_of_ms":MS+5000},
    {"reason":"等待独立的开盘基准"}, None
])
def test_missing_model_or_invalid_signal_never_fills(db, model):
    step(db, 3500)
    db.observe(MARKET, books(5000), model, MS+5000)
    snap = db.snapshot(MS+5000)
    assert not snap["trades"] and snap["decisions"][0]["action"] == "WAIT"
    assert snap["decisions"][0]["p_up"] is None


def test_missing_book_invalidates_pending_and_expired_round_cannot_fill(db):
    step(db, 100)
    db.observe(MARKET, {}, {"p_up":.8, "as_of_ms":MS+1500}, MS+1500)
    assert not step(db, 2600)["trades"]
    assert not step(db, 300000)["trades"]
    assert db.snapshot(MS+300000)["decisions"][0]["action"] == "WAIT"
    assert not db.unresolved(MS+301000)


def test_after_fee_edge_and_depth_threshold(db):
    assert step(db, 50, p=.535)["decisions"][0]["action"] == "WAIT"
    assert step(db, 1300, p=.535)["decisions"][0]["edge"] == pytest.approx(.025)
    step(db, 2400, p=.8)
    bad = books(3600)
    bad["up"]["asks"] = [(.5,4),(.51,20)]
    db.observe(MARKET, bad, {"p_up":.8,"as_of_ms":MS+3600}, MS+3600)
    assert not db.snapshot(MS+3600)["trades"]


def test_full_exit_locks_round_and_independent_round_can_enter(db):
    step(db, 100)
    step(db, 1200)
    step(db, 2400, p=.15)
    exited = step(db, 3600, p=.15)
    assert exited["positions"] == [] and exited["account"]["early_exits"] == 1
    step(db, 4800)
    assert len(step(db, 6000)["trades"]) == 2
    nxt = dict(MARKET,start=START+300,end=START+600,slug=f"btc-updown-5m-{START+300}")
    step(db, 300000, market=nxt)
    assert step(db, 301100, market=nxt)["account"]["entries"] == 2
