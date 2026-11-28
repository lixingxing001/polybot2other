import json
import sqlite3
import time

import pytest

from polybot2other.independent_event_ledger import EventLedger
from polybot2other.independent_event_paper import EventWorker

NOW = 1_790_000_000_000


def market(i=0, event="group"):
    return {
        "condition": f"condition-{i}",
        "slug": f"market-{i}",
        "tokens": [f"yes-{i}", f"no-{i}"],
        "event": event,
        "outcomes": ["Yes", "No"],
        "end": NOW // 1000 + 3600,
        "category": "Politics",
        "title": f"Event {i}",
    }


def book(now=NOW):
    return {
        "asks": [[0.90, 5], [0.91, 30]],
        "bids": [[0.88, 30]],
        "source_ms": now - 200,
        "requested_ms": now - 70,
        "received_ms": now - 10,
        "min_size": 5,
        "tick": 0.01,
        "fee_rate": 0.02,
        "fee_exponent": 1,
    }


def model(effective, quote):
    assert quote <= effective
    return {
        "n": 90,
        "wins": 86,
        "weeks": 7,
        "allowed": True,
        "p_estimate": 0.963,
        "p_lower": 0.946,
        "price_band": "0.90–0.95",
        "horizon_band": "0–1 d",
    }


def buy(ledger, m=None, b=None, now=NOW, cycle=1, estimate=model):
    m = m or market()
    return ledger.consider(
        m, m["tokens"][0], b if b is not None else book(now), now, cycle, estimate
    )


def test_entry_fees_order_depth_and_official_result(tmp_path):
    l = EventLedger(tmp_path / "paper.db", NOW)
    r = buy(l)
    assert r["decision"] == "BUY" and 9.97 < r["cost"] <= 10 and r["fee"] > 0
    assert r["effective_price"] > r["quote_price"] > 0.9
    assert (
        r["n"] == 90
        and r["p_lower"] == 0.946
        and r["edge"] == pytest.approx(0.946 - r["effective_price"])
    )
    l.close()
    l = EventLedger(tmp_path / "paper.db", NOW + 10_000)
    m = market()
    assert buy(l) == r
    assert buy(l, cycle=2)["decision"] == "SKIP"
    assert l.consider(m, m["tokens"][1], book(), NOW, 3, model)["decision"] == "SKIP"
    snap = l.snapshot(NOW)
    assert snap["counts"] == {"decisions": 3, "buys": 1, "skips": 2}
    assert snap["accounts"][0]["cash"] == pytest.approx(100 - r["cost"])
    assert snap["positions"][0]["value"] < r["shares"] * 0.88
    assert l.snapshot(NOW + 50_000)["accounts"][0]["nav"] is None
    assert l.holdings() == [m]
    with pytest.raises(ValueError):
        l.settle(m, {m["tokens"][0]: 0.99, m["tokens"][1]: 0.01}, NOW + 1000)
    assert l.settle(m, dict(zip(m["tokens"], [1, 0])), NOW + 1000)
    assert not l.settle(m, dict(zip(m["tokens"], [1, 0])), NOW + 1500)
    snap = l.snapshot(NOW + 2000)
    assert snap["accounts"][0]["cash"] == pytest.approx(100 - r["cost"] + r["shares"])
    assert snap["accounts"][0]["realized"] == pytest.approx(r["shares"] - r["cost"])
    assert "net_pnl" in snap["settlements"][0] and not l.holdings()
    assert buy(l, cycle=4)["decision"] == "SKIP"
    l.close()


@pytest.mark.parametrize(
    "patch",
    [
        {"source_ms": NOW - 32_000},
        {"received_ms": NOW - 4000, "source_ms": NOW - 6000},
        {"bids": [[0.90, 40]]},
        {"min_size": 100},
        {"asks": []},
        {"fee_rate": "nan"},
        {"asks": [[0.90, -2]]},
        {"asks": [[0.90, 4], [0.90, 5]]},
        {"asks": [[0.899, 100]]},
        {"asks": [[0.90, 1.5]]},
    ],
)
def test_ineligible_books_never_spend(tmp_path, patch):
    l = EventLedger(tmp_path / "test.db", NOW)
    assert buy(l, b={**book(), **patch})["decision"] == "SKIP"
    assert l.snapshot(NOW)["accounts"][0]["cash"] == 100
    l.close()


def test_caps_fees_per_event_global_and_no_cash_loss_at_void(tmp_path):
    l = EventLedger(tmp_path / "test.db", NOW)
    records = [buy(l, market(i, str(i // 3))) for i in range(14)]
    assert all(r["decision"] == "SKIP" for i, r in enumerate(records) if i % 3 == 2)
    held = l.snapshot(NOW)["positions"]
    assert 79 < sum(p["cost"] for p in held) <= 80
    for g in {p["event"] for p in held}:
        assert sum(p["cost"] for p in held if p["event"] == g) <= 20
    assert l.settle(market(0, "0"), {"yes-0": 0.5, "no-0": 0.5}, NOW + 5000)
    assert buy(l, market(100, "new"), now=NOW + 6000)["decision"] == "BUY"
    assert l.snapshot(NOW + 6000)["accounts"][0]["settled_drawdown"] > 0
    l.close()


def test_calibration_uncertainty_and_effective_cost_are_binding(tmp_path):
    l = EventLedger(tmp_path / "test.db", NOW)
    for i, change in enumerate(
        [
            {"allowed": False, "reason": "样本不足"},
            {"p_lower": 0.902},
            {"p_lower": float("nan")},
            {"n": 0},
            {"wins": 91},
        ]
    ):

        def evaluate(effective, quote, change=change):
            return {**model(effective, quote), **change}

        r = buy(l, market(i), estimate=evaluate)
        assert r["decision"] == "SKIP"
    assert not l.holdings()
    l.close()


def test_worker_scans_without_wallet_and_records_a_decision(tmp_path):
    m = market()
    calls = []

    class Feed:
        def discover(self, now):
            calls.append("discover")
            return [m]

        def refresh_history(self, now, needs=()):
            return [1, 2, 3]

        def book(self, market, token):
            calls.append(("book", token))
            return book()

        def evaluate(self, market, token, price, now, samples, *, quote_price):
            calls.append(("model", token))
            return model(price, quote_price)

        def resolution(self, market):
            return dict(zip(m["tokens"], [0, 1]))

    l = EventLedger(tmp_path / "test.db", NOW)
    w = EventWorker(l, Feed(), clock=lambda: NOW)
    try:
        until = time.monotonic() + 2
        while time.monotonic() < until and not w.snapshot()["settlements"]:
            w.step()
            time.sleep(0.002)
        s = w.snapshot()
        assert set(s["counts"]) == {"buys", "skips", "decisions"}
        assert s["health"]["market_count"] == 1 and s["health"]["sample_count"] == 3
        assert s["health"]["scan_ms"] == NOW and s["health"]["history_ms"] == NOW
        assert (
            s["settlements"]
            and s["mode"] == "PAPER_ONLY"
            and s["strategy_id"] == "EVENT_VALUE_PAPER_V2"
        )
        assert len(s["accounts"]) == 1 and s["accounts"][0]["id"] == "event"
        assert "discover" in calls and ("book", m["tokens"][0]) in calls
    finally:
        w.close()
        l.close()


def test_foreign_ledger_refused(tmp_path):
    p = tmp_path / "other.db"
    with sqlite3.connect(p) as c:
        c.execute("CREATE TABLE existing_wallet(cash)")
    with pytest.raises(ValueError, match="独立"):
        EventLedger(p)


def test_cold_scan_publishes_heartbeat_while_public_sources_are_slow(tmp_path):
    import json
    from threading import Event

    from polybot2other.independent_event_paper import publish

    gate = Event()

    class Feed:
        def discover(self, now):
            gate.wait(2)
            return []

        def refresh_history(self, now, needs=()):
            gate.wait(2)
            return []

        def book(self, *args):
            raise AssertionError("No discovered markets")

        def resolution(self, *args):
            raise AssertionError("No holdings")

    ledger = EventLedger(tmp_path / "state.db", NOW)
    worker = EventWorker(ledger, Feed(), clock=lambda: NOW)
    try:
        worker.step()
        publish(tmp_path / "status.json", worker.snapshot())
        status = json.loads((tmp_path / "status.json").read_text())
        assert status["health"]["heartbeat_ms"] == NOW
        assert status["health"]["discovery_ms"] is None
        assert status["health"]["history_ms"] is None
        assert status["health"]["in_progress"]["history"] == 1
        assert status["accounts"][0]["nav"] == 100
    finally:
        gate.set()
        worker.close()
        ledger.close()


def test_decision_window_uses_latest_in_scope_results_without_replaying_history(tmp_path):
    class Feed:
        def evaluate(self, m, token, price, now, samples, *, quote_price):
            result = {**model(price, quote_price), "allowed": False, "reason": "胜率下限不够"}
            if token == "no-0":
                return {**result, "n": 1, "wins": 1, "weeks": 1, "p_lower": .99}
            if token == "yes-1":
                return {**result, "price_band": None, "weeks": 0, "n": 0, "p_lower": None}
            return {**result, "p_lower": .89 if token == "yes-0" else .88}

    ledger = EventLedger(tmp_path / "window.db", NOW)
    now = [NOW]
    worker = EventWorker(ledger, Feed(), clock=lambda: now[0])
    markets = [market(i) for i in range(3)]
    worker.markets = {m["condition"]: m for m in markets}
    worker.health["discovery_ms"] = NOW
    try:
        for i, m in enumerate(markets):
            for token in m["tokens"]:
                issue = "缺少双边报价" if token == "no-1" else None
                worker._decide((m, token), NOW, 1, book(), error=issue)
        # Seeing the same side again changes its latest classification.
        worker._decide((markets[2], "no-2"), NOW+1000, 2, None, error="等待报价")
        now[0] += 1000
        result = worker.snapshot()["decision_window"]
        assert result["checked_markets"] == 3 and result["checked_outcomes"] == 6
        assert result["active_outcomes"] == 6 and result["window_seconds"] == 90
        assert result["groups"] == {"ready": 2, "sample_short": 1, "out_of_scope": 1, "other": 2}
        assert result["best"]["token"] == "yes-0" and result["best"]["edge"] < 0
        # Market rotation removes the former best immediately.
        del worker.markets["condition-0"]
        assert worker.decision_window(now[0])["best"]["token"] == "yes-2"
        now[0] = NOW + 90_001
        result = worker.decision_window(now[0])
        assert result["active_outcomes"] == 4 and result["checked_outcomes"] == 1
        assert result["best"] is None and result["groups"]["other"] == 1
        now[0] += 1000
        assert worker.decision_window(now[0])["checked_outcomes"] == 0
    finally:
        worker.close()
        ledger.close()

    reopened = EventLedger(tmp_path / "window.db")
    worker = EventWorker(reopened, Feed(), clock=lambda: NOW)
    try:
        worker.markets = {m["condition"]: m for m in markets}
        snapshot = worker.snapshot()
        assert snapshot["counts"]["decisions"] == 7
        assert snapshot["decision_window"]["checked_outcomes"] == 0
    finally:
        worker.close()
        reopened.close()


def test_affordable_skip_freezes_distinct_forward_forecast_and_settles_without_cash(tmp_path):
    def no_edge(effective, quote):
        return {**model(effective, quote), "allowed": False, "reason":"扣费后优势不足",
                "p_estimate": .87, "p_lower": .82}
    l = EventLedger(tmp_path / "test.db", NOW)
    m = market()
    m2 = {**market(2), "event":m["event"]}
    try:
        assert buy(l, m, estimate=no_edge)["decision"]=="SKIP"
        buy(l, m2, cycle=2, estimate=no_edge)
        assert l.snapshot(NOW)["forward_validation"]["recorded"]==1
        assert l.forecasts_due(m["end"]-1)==[] and l.forecasts_due(m["end"]) == [m]
        assert l.settle(m2, dict(zip(m2["tokens"],(0,1))),NOW+31_000) is False
        assert l.settle(m, dict(zip(m["tokens"],(0,1))),NOW+31_000) is False
        assert l.forecasts_due(m["end"]) == []
        assert not l.settle(m, dict(zip(m["tokens"],(1,0))),NOW+41_000)
        snap=l.snapshot(NOW+41_000)
        f=snap["forward_validation"]
        assert f["scored"]==1 and f["void"]==0
        assert f["model_brier"]==pytest.approx(.87**2) and f["market_brier"]==pytest.approx(.89**2)
        assert snap["accounts"][0]["cash"]==100 and snap["counts"]["buys"]==0
    finally:
        l.close()


def test_history_needs_counts_independent_recent_parents_and_ignores_winners(tmp_path):
    from polybot2other.independent_event_feed import horizon_band
    m = market()
    l = EventLedger(tmp_path/"db", NOW)
    w = EventWorker(l, object(), clock=lambda: NOW)
    expiry = NOW//1000 + 24*3600
    entry = dict(condition="c", token="t", at=NOW, end=expiry, event="e", price_band="99–<100¢",
                 category="政治", side="No", horizon_band=horizon_band(expiry-NOW//1000), n=12, weeks=2, wins=12)
    for i, update in enumerate([{}, {"wins":0}, {"event":"e2"}, {"event":"enough","n":40,"weeks":5},
                                {"event":"stale","at":NOW-20*60_000-1}, {"event":"almost-due","end":NOW//1000+20}]):
        w.sample_requests[(str(i),"t")]={**entry,**update}
    try:
        assert w.history_needs(NOW)==[dict(category="政治", side="No", price_band=entry["price_band"],
                                           horizon_band=entry["horizon_band"], events=2)]
    finally:
        w.close()
        l.close()


def reject_price(effective, quote):
    return {**model(effective, quote), "allowed": False, "reason": "历史样本不足", "n": 0, "wins": 0}


def test_price_benchmark_minimum_confirmation_dedupe_cash_and_payout(tmp_path):
    path = tmp_path / "control.db"
    ledger = EventLedger(path, NOW)
    m = market()
    buy(ledger, m, estimate=reject_price)
    buy(ledger, market(2), estimate=reject_price)
    before = ledger.snapshot(NOW)["price_benchmark"]
    assert (before["checked"],before["pending"],before["fills"]) == (1,1,0)
    assert 4.5 < before["reserve"] < 4.6 and before["available"] + before["reserve"] == pytest.approx(100)
    ledger.close()
    ledger = EventLedger(path, NOW+1500)
    b = ledger.benchmark
    second = {**book(NOW+2200), "asks":[[.89,3],[.90,5]]}
    b.read_book(m, "yes-0", second, NOW+2200)
    b.read_book(m, "yes-0", second, NOW+2300)
    snap = ledger.snapshot(NOW+2300)
    r = snap["price_benchmark"]
    assert snap["counts"]["buys"] == 0 and snap["accounts"][0]["nav"] == 100
    assert r["fills"] == r["open"] == 1 and r["first_fill"]["qty"] == 5
    assert r["reserve"] == 0 and r["cost"] == pytest.approx(4.47 + r["fees"])
    assert r["start_ms"] == NOW and r["unrealized"] < 0
    assert ledger.snapshot(NOW+100_000)["price_benchmark"]["nav"] is None
    with pytest.raises(ValueError): ledger.settle(m, {"yes-0":1, "no-0":1},NOW+3600_001)
    ledger.settle(m, {"yes-0":1,"no-0":0}, NOW+3600_002)
    ledger.settle(m, {"yes-0":1,"no-0":0}, NOW+3600_003)
    settled = ledger.snapshot(NOW+3600_004)["price_benchmark"]
    assert settled["settled"] == 1 and settled["open"] == 0
    assert settled["available"] == pytest.approx(100+5-r["cost"])
    assert settled["nav"] == settled["available"] and settled["realized"] == pytest.approx(5-r["cost"])
    ledger.close()


@pytest.mark.parametrize("mutation,age",[
    ({"asks":[[.91,30]]},2000),
    ({"asks":[[.90,4]]},2000),
    ({"requested_ms":NOW-100},2000),
    ({"source_ms":NOW-500},2000),
    ({"source_ms":NOW-200},2000),
    ({"bids":[]},2000),
    ({},31000),
])
def test_first_confirmation_failure_never_retries_or_moves_to_sibling(tmp_path,mutation,age):
    ledger = EventLedger(tmp_path/"control",NOW)
    m = market()
    buy(ledger,m,estimate=reject_price)
    ledger.benchmark.read_book(m,"yes-0",{**book(NOW+age),**mutation},NOW+age)
    buy(ledger,market(1),now=NOW+age+1000,cycle=3,estimate=reject_price)
    ledger.benchmark.read_book(m,"yes-0",book(NOW+age+1500),NOW+age+1500)
    s = ledger.snapshot(NOW+age+1500)["price_benchmark"]
    assert (s["fills"],s["missed"],s["checked"],s["available"],s["reserve"])==(0,1,1,100,0)
    ledger.close()


def test_benchmark_cash_and_category_caps_apply_to_pending_and_open_orders(tmp_path):
    ledger = EventLedger(tmp_path/"control",NOW)
    # Four ticket requests in each category cost a little over $18. The fifth
    # would violate its category cap. Overall room runs out before the fifth group.
    for i in range(40):
        m = {**market(i,event=f"event-{i}"),"category":f"group-{i//6}"}
        buy(ledger,m,estimate=reject_price)
    b = ledger.benchmark
    s = b.summary(NOW)
    assert 60<s["reserve"]<=80 and s["available"]>=20 and s["missed"]>0
    for row in b.active():
        m=json.loads(row["market"])
        b.read_book(m,row["token"],book(NOW+2000),NOW+2000)
    s=b.summary(NOW+2000)
    assert s["reserve"] == 0 and s["open"]>=15 and s["available"]>=20 and s["cost"]<=80
    max_category = ledger.db.execute("SELECT max(basis) FROM (SELECT sum(gross+fee) AS basis FROM event_price_orders GROUP BY category)").fetchone()[0]
    assert max_category<=20_000_000
    ledger.close()


def test_benchmark_new_range_samples_only_and_small_minimum_ticket(tmp_path):
    path = tmp_path/"control"
    ledger = EventLedger(path,NOW+100)
    buy(ledger,now=NOW,estimate=reject_price)
    buy(ledger,market(1),{**book(NOW+150),"asks":[[.97,150]]},now=NOW+150,estimate=reject_price)
    buy(ledger,{**market(2),"end":NOW//1000+9*86400},now=NOW+160,estimate=reject_price)
    assert ledger.benchmark.summary(NOW+170)["checked"]==0
    buy(ledger,market(3),{**book(NOW+180),"min_size":1},now=NOW+180,estimate=reject_price)
    assert 1.9 < ledger.benchmark.summary(NOW+180)["reserve"] <= 2
    ledger.benchmark.expire(NOW+32000)
    assert ledger.benchmark.summary(NOW+32000)["missed"]==1
    ledger.close()


def test_benchmark_worker_fetches_second_book_and_settles_after_rotation(tmp_path):
    m = market()
    now = [NOW]
    calls = []
    class Feed:
        def discover(self, _): return [m] if now[0]==NOW else []
        def refresh_history(self, *args): return []
        def book(self, m, token):
            calls.append((now[0], token))
            snapshot = book(now[0])
            if token==m["tokens"][1]:
                snapshot.update(asks=[[.11,50]], bids=[[.1,50]])
            return snapshot
        def evaluate(self, m, token, effective, t, history, *,quote_price):
            return reject_price(effective, quote_price)
        def resolution(self, m): return dict(zip(m["tokens"],[1,0]))
    db=EventLedger(tmp_path/"db", NOW)
    w=EventWorker(db,Feed(),clock=lambda:now[0])
    def until(predicate):
        deadline=time.monotonic()+2
        while not predicate() and time.monotonic()<deadline:
            w.step()
            time.sleep(.002)
        assert predicate()
    try:
        until(lambda: db.benchmark.summary(now[0])["pending"]==1)
        assert db.benchmark.summary(now[0])["fills"]==0
        now[0]+=2000
        until(lambda: db.benchmark.summary(now[0])["fills"]==1)
        assert (NOW+2000,"yes-0") in calls
        assert not db.holdings()
        now[0]=m["end"]*1000+1000
        until(lambda: db.benchmark.summary(now[0])["settled"]==1)
        snap=w.snapshot()
        assert snap["accounts"][0]["cash"]==100 and snap["counts"]["buys"]==0
        assert snap["price_benchmark"]["realized"]>0
    finally:
        w.close()
        db.close()
