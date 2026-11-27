from contextlib import closing

import pytest

from polybot2other.split_ledger import SplitLedger

START = 1_800_000_000
BOOT = (START - 200) * 1000
M = {
    "slug": f"btc-updown-5m-{START}",
    "condition": "C",
    "start": START,
    "end": START + 300,
    "up": "u",
    "down": "d",
}


@pytest.fixture
def ledger(tmp_path):
    with closing(SplitLedger(tmp_path / "split.sqlite", start_ms=BOOT)) as obj:
        obj.set_paper_limit(
            5
        )  # The original $5 cohort exercises legacy execution behaviour.
        yield obj


def books(ms, bid=0.49, ask=0.51, depth=3, minimum=5):
    return {
        token: {
            "bids": [(bid, 100)],
            "asks": [(ask, depth), (0.8, 2)],
            "source_ms": ms,
            "received_ms": ms,
            "tick": 0.01,
            "min_size": minimum,
            "fee_rate": 0.05,
        }
        for token in ("u", "d")
    }


def event(key, at, side="BUY", token="u", px=0.8, size=1):
    return {
        "key": key,
        "at_ms": at,
        "token": token,
        "side": side,
        "price": px,
        "size": size,
    }


def account(obj, id, ms):
    return next(a for a in obj.snapshot(ms)["accounts"] if a["id"] == id)


def test_split_settles_real_evidence_and_deduplicates(ledger):
    ms = BOOT + 100
    ledger.process(M, books(ms), [], [], ms)
    assert account(ledger, "split", ms)["cash"] == 95
    assert account(ledger, "split", ms)["reserved"] == 5
    assert account(ledger, "copy", ms)["cash"] == 100
    assert ledger.unsettled() == [M]
    first = event("1", ms + 1000, size=1)
    ledger.process(M, books(ms + 1000), [first, first], [], ms + 1000)
    assert account(ledger, "split", ms + 1000)["fills"] == 0
    ignored = [
        event("before", ms),
        event("sell", ms + 1600, side="SELL", size=10),
        event("cheap", ms + 1500, px=0.79, size=100),
    ]
    fill = event("2", ms + 1500, size=3)
    ledger.process(M, books(ms + 2000), [fill, first, fill, *ignored], [], ms + 2000)
    a = account(ledger, "split", ms + 2000)
    assert (
        a["fills"] == 1
        and a["cash"] == 96.6
        and a["reserved"] == 4
        and a["realized"] == 0.6
    )
    assert ledger.settle(M["slug"], "Up", M["end"] * 1000 - 1) is False
    assert ledger.settle(M["slug"], "Up", M["end"] * 1000)
    assert not ledger.settle(M["slug"], "Down", (M["end"] + 1) * 1000)
    assert account(ledger, "split", M["end"] * 1000)["realized"] == -0.4
    assert ledger.unsettled() == []


@pytest.mark.parametrize("case", ["late", "crossed", "min", "expired", "marketable"])
def test_preopen_guard(ledger, case):
    ms = START * 1000 if case == "late" else BOOT + 1000
    book = books(
        ms - 3001 if case == "expired" else ms, minimum=6 if case == "min" else 5
    )
    if case == "crossed":
        book["d"]["bids"] = [(0.6, 10)]
    if case == "marketable":
        book["d"].update(bids=[(0.8, 10)], asks=[(0.82, 20)])
    ledger.process(M, book, [], [], ms)
    assert account(ledger, "split", ms)["events"] == 0


def test_restart_rebuilds_queue_and_does_not_copy_history(tmp_path):
    path = tmp_path / "ledger.sqlite"
    ms = BOOT + 100
    with closing(SplitLedger(path, start_ms=BOOT)) as obj:
        obj.process(M, books(ms), [], [], ms)
        assert obj.snapshot(ms)["started_ms"] == BOOT
    later = ms + 2000
    with closing(SplitLedger(path, start_ms=later)) as obj:
        old = event("old", ms + 1000, size=50)
        obj.process(M, books(later), [old], [{**old, "side": "SELL"}], later)
        assert account(obj, "split", later)["fills"] == 0
        assert account(obj, "copy", later)["fills"] == 0
        assert obj.snapshot(later)["started_ms"] == BOOT
        assert obj.snapshot(later + 6000)["accounts"][0]["equity"] is None


def test_release_from_missing_books_requires_new_public_evidence(ledger):
    ms = BOOT + 100
    ledger.process(M, books(ms), [], [], ms)
    ledger.process(M, {}, [event("unseen", ms + 1000, size=70)], [], ms + 1000)
    ledger.process(
        M, books(ms + 2000), [event("unseen", ms + 1000, size=70)], [], ms + 2000
    )
    assert account(ledger, "split", ms + 2000)["fills"] == 0
    ledger.settle(M["slug"], "Void", M["end"] * 1000)
    assert account(ledger, "split", M["end"] * 1000)["equity"] == 100


def test_equivalent_buy_waits_for_observation_then_walks_depth_and_settles(ledger):
    ms = START * 1000 + 200
    trade = event("his sell", ms - 100, side="SELL", token="u", px=0.50, size=100)

    def offer(at):
        b = books(at)
        b["d"].update(bids=[(0.47, 100)], asks=[(0.48, 2), (0.49, 100), (0.50, 20)])
        return b

    ledger.process(M, offer(ms - 300), [], [trade], ms)
    assert account(ledger, "copy", ms)["fills"] == 0
    ledger.process(M, offer(ms + 1000), [], [], ms + 1000)
    a = account(ledger, "copy", ms + 1000)
    p = ledger.snapshot(ms + 1000)["positions"][0]
    assert p["outcome"] == "Down" and p["shares"] > 5
    assert 95 <= a["cash"] < 95.01 and a["exposure"] <= 5
    assert a["realized"] == 0 and a["equity"] == round(a["cash"] + p["value"], 6)
    ledger.process(
        M,
        offer(ms + 2000),
        [],
        [trade, event("more", ms + 1900, side="SELL", px=0.50, size=20)],
        ms + 2000,
    )
    assert account(ledger, "copy", ms + 2000)["fills"] == 1
    ledger.settle(M["slug"], "Down", M["end"] * 1000)
    a = account(ledger, "copy", M["end"] * 1000)
    assert (
        a["realized"] == round(p["shares"] - p["basis"], 6) and a["equity"] == a["cash"]
    )
    assert account(ledger, "split", ms)["cash"] == 100


def test_delayed_direction_unknown_insufficient_and_fee_guard(ledger):
    ms = START * 1000 + 50
    b = books(ms)
    b["d"].update(bids=[(0.49, 20)], asks=[(0.50, 50)])
    # 50c quote is within the raw limit but all-in price is above the 51c ceiling.
    bad = event("fee-gap", ms - 5, side="SELL", px=0.5, size=50)
    ledger.process(
        M,
        b,
        [],
        [
            bad,
            event("boot", BOOT - 1, side="SELL"),
            event("late", ms - 31_000, side="SELL"),
        ],
        ms,
    )
    assert account(ledger, "copy", ms)["events"] == 0
    assert [(x["action"], x["key"]) for x in ledger.snapshot(ms)["recent"]] == [
        ("SKIP", "fee-gap"),
        ("SIGNAL", "fee-gap"),
    ]
    b["d"].update(bids=[(0.44, 100)], asks=[(0.45, 2)])
    ledger.process(
        M, b, [], [event("thin", ms - 4, side="SELL", px=0.50, size=100)], ms
    )
    assert account(ledger, "copy", ms)["events"] == 0


def test_old_observation_one_market_can_never_pay_twice(ledger):
    ms = BOOT + 1000
    ledger.process(M, books(ms), [], [], ms)
    with pytest.raises(ValueError, match="冲突"):
        ledger.process({**M, "down": "imposter"}, books(ms), [], [], ms)
    assert account(ledger, "split", ms)["cash"] == 95


def test_missing_public_tape_independently_resets_existing_maker_queue(ledger):
    ms = BOOT + 100
    ledger.process(M, books(ms), [], [], ms)
    ledger.process(M, books(ms + 1000), None, None, ms + 1000)
    ledger.process(
        M, books(ms + 2000), [event("during", ms + 1500, size=30)], [], ms + 2000
    )
    assert account(ledger, "split", ms + 2000)["fills"] == 0
    assert any(row["action"] == "RESET" for row in ledger.snapshot(ms + 2000)["recent"])
    ledger.process(
        M, books(ms + 3000), [event("later", ms + 2500, size=9)], None, ms + 3000
    )
    assert account(ledger, "split", ms + 3000)["fills"] == 1


def test_price_priority_maker_queue_and_late_trade_after_crossing(ledger):
    ms = BOOT + 100
    book = books(ms)
    book["u"]["asks"] = [(0.51, 999_999), (0.8, 2_000)]
    ledger.process(M, book, [], [], ms)
    assert (
        next(
            r
            for r in ledger.snapshot(ms)["recent"]
            if r["action"] == "POST" and r["side"] == "Up"
        )["queue"]
        == 2000
    )
    tape = [
        event("same", ms + 200, size=10),
        event("lower", ms + 110, size=999_999, px=0.51),
        event("through", ms + 300, size=0.75, px=0.82),
    ]
    ledger.process(M, books(ms + 500), tape, [], ms + 500)
    ledger.process(
        M, books(ms + 600), [*tape, event("delayed", ms + 150, size=100)], [], ms + 600
    )
    sale = next(r for r in ledger.snapshot(ms + 600)["recent"] if r["action"] == "SELL")
    assert sale["shares"] == 0.75 and sale["price"] == 0.8 and sale["queue"] == 0
    assert account(ledger, "split", ms + 600)["cash"] == 95.60


def test_copy_during_one_poll_only_when_book_arrives_after_public_observation(ledger):
    ms = START * 1000 + 800
    signal = {
        **event("a", ms - 500, side="SELL", px=0.5, size=25),
        "observed_ms": ms - 200,
    }
    b = books(ms - 100)
    b["d"].update(bids=[(0.46, 100)], asks=[(0.48, 20)])
    ledger.process(M, b, [], [signal], ms)
    assert account(ledger, "copy", ms)["fills"] == 1
    log = ledger.snapshot(ms)["recent"]
    assert log[0]["action"] == "BUY" and log[1]["at_ms"] == ms - 200


def test_preopen_retries_without_spamming_and_records_last_skip_once(ledger):
    ms = BOOT + 1000
    ledger.process(M, {}, None, [], ms)
    ledger.process(M, books(ms + 1000, minimum=10), [], [], ms + 1000)
    assert ledger.snapshot(ms + 1000)["recent"] == []
    for shift in (0, 1000):
        at = START * 1000 + shift
        ledger.process(M, books(at), [], [], at)
    log = ledger.snapshot(at)["recent"]
    assert (
        len(log) == 1 and log[0]["action"] == "SKIP" and "最低挂单" in log[0]["reason"]
    )


def test_completed_event_drawdown_excludes_open_market_marks_and_counts_blank(ledger):
    for i, winner in enumerate(["Up", "Down", "Up", "Up", "Down"]):
        start = START + 300 * i
        m = {
            **M,
            "slug": f"btc-updown-5m-{start}",
            "condition": f"C{i}",
            "start": start,
            "end": start + 300,
        }
        ms = (start - 10) * 1000
        ledger.process(m, books(ms), [], [], ms)
        if i < 4:
            ledger.process(
                m,
                books(ms + 1000),
                [event(str(i), ms + 500, px=0.81, size=1)],
                [],
                ms + 1000,
            )
        assert ledger.settle(m["slug"], winner, m["end"] * 1000)
    s = ledger.snapshot((START + 5 * 300) * 1000)
    a = s["accounts"][0]
    assert a["settled_pnl"] == 0.2 and a["cash"] == 100.2
    assert a["settled_drawdown"] == 0.4 and a["settled_events"] == 5
    assert (
        a["unfilled_events"] == 1
        and a["open_events"] == 0
        and a["fees"] == a["rebates"] == 0
    )
    assert [r["pnl"] for r in s["settlements"]] == [0, -0.2, -0.2, 0.8, -0.2]


def test_wallet_execution_evidence_and_fee_reconciliation(ledger):
    ms = START * 1000 + 800
    signal = {
        **event("fresh", ms - 500, side="SELL", px=0.5, size=25),
        "observed_ms": ms - 200,
    }
    b = books(ms - 100)
    b["d"].update(bids=[(0.46, 100)], asks=[(0.48, 20)])
    ledger.process(M, b, [], [signal], ms)
    ledger.settle(M["slug"], "Down", M["end"] * 1000)
    s = ledger.snapshot(M["end"] * 1000)
    [trade] = s["copy_entries"]
    a = next(a for a in s["accounts"] if a["id"] == "copy")
    result = s["settlements"][0]
    assert a["fees"] == result["fees"] == trade["fee"] > 0 and a["rebates"] == 0
    assert result["pnl"] == a["settled_pnl"] == a["realized"]
    assert trade["effective_price"] == pytest.approx(trade["amount"] / trade["shares"])
    assert trade["leader_price"] == trade["expected_price"] == 0.5
    assert trade["price_gap"] == pytest.approx(trade["effective_price"] - 0.5)
    assert trade["observation_delay_ms"] == 300 and trade["delay_ms"] == 500


def test_unconfirmed_settlements_cannot_exhaust_other_arm_or_overdraw(ledger):
    for i in range(21):
        start = START + i * 300
        market = {
            **M,
            "slug": f"btc-updown-5m-{start}",
            "condition": str(i),
            "start": start,
            "end": start + 300,
        }
        ms = (start - 10) * 1000
        ledger.process(market, books(ms), [], [], ms)
    at = start * 1000
    ledger.process(market, books(at), [], [], at)
    a = account(ledger, "split", at)
    assert a["cash"] == 0 and a["exposure"] == 100
    assert a["events"] == 20 and a["skipped"] == 1
    assert account(ledger, "copy", at)["cash"] == 100
