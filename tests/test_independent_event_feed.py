import json

import pytest

from polybot2other import independent_event_feed as mod

NOW = 1_795_800_000
COND = "0x" + "a" * 64
M = {
    "slug": "event-q",
    "condition": COND,
    "event": "current-event",
    "end": NOW + 6 * 3600,
    "tokens": ["11", "22"],
    "outcomes": ["Yes", "No"],
    "category": "政治",
    "title": "Question?",
    "feesEnabled": False,
}


def gamma(m=M, **kw):
    row = {
        "question": m["title"],
        "slug": m["slug"],
        "conditionId": m["condition"],
        "events": [{"slug": m["event"]}],
        "clobTokenIds": json.dumps(m["tokens"]),
        "outcomes": json.dumps(m["outcomes"]),
        "outcomePrices": '["0.85","0.15"]',
        "endDate": mod.utc(m["end"]).isoformat(),
        "startDate": mod.utc(m["end"] - 7 * mod.DAY).isoformat(),
        "closed": False,
        "acceptingOrders": True,
    }
    return {**row, **kw}


def historic(m=M):
    return {
        **m,
        "opened": m["end"] - 8 * mod.DAY,
        "closed": m["end"] + 1,
        "verified_at": m["end"] + 100,
        "payouts": {"11": 1.0, "22": 0.0},
    }


def trade(at, price=0.85, token="11", tx="0x1234", **kw):
    return dict(
        {
            "timestamp": at,
            "token_id": token,
            "condition_id": COND,
            "side": "BUY",
            "size": 10,
            "transaction_hash": tx,
            "outcome": "Yes" if token == "11" else "No",
            "price": price,
        },
        **kw,
    )


def page(*rows, more=False):
    return {
        "data": list(rows),
        "pagination": {"has_more": more, "next_cursor": "next" if more else None},
    }


def sample(i, **kw):
    at = NOW - 30 * mod.DAY + i * mod.DAY
    return {
        "event": f"hist-{i}",
        "category": "政治",
        "side": "Yes",
        "condition": str(i),
        "token": "11",
        "at": at,
        "closed": at + 7 * mod.HOUR,
        "verified_at": NOW - 1,
        "anchor": at + 1,
        "win": True,
        "price_band": mod.price_band(0.85),
        "horizon_band": mod.horizon_band(6 * 3600),
        **kw,
    }


def test_attribution_dedup_no_future_leakage_and_gross_net_separate():
    valid = [sample(i) for i in range(24)]
    noise = [
        sample(26, **v)
        for v in (
            {"event": M["event"]},
            {"verified_at": NOW + 4},
            {"side": "No"},
            {"category": "体育"},
            {"closed": NOW + 1},
            {"at": NOW + 20},
            {"horizon_band": mod.horizon_band(50 * 3600)},
            {"price_band": mod.price_band(0.99)},
        )
    ]
    result = mod.IndependentEventFeed.evaluate(
        M, "11", 0.856, NOW, valid * 4 + noise, quote_price=0.85
    )
    assert result["n"] == result["wins"] == 24
    assert 0.898 < result["p_lower"] < 0.900
    assert result["weeks"] >= 3 and result["allowed"]
    assert not mod.IndependentEventFeed.evaluate(
        M, "11", 0.899, NOW, valid, quote_price=0.85
    )["allowed"]
    assert not mod.IndependentEventFeed.evaluate(
        M, "11", 0.855, NOW, valid[:19], quote_price=0.85
    )["allowed"]
    same_week = [
        {**s, "at": NOW - 3600, "anchor": NOW - 3500, "closed": NOW - 10} for s in valid
    ]
    assert not mod.IndependentEventFeed.evaluate(
        M, "11", 0.854, NOW, same_week, quote_price=0.85
    )["allowed"]


def test_price_boundaries_and_zero_evidence():
    assert [mod.price_band(p) for p in (0.799, 0.8, 0.90, 0.95, 0.97, 0.99, 1)] == [
        None
    ] + [r[2] for r in mod.PRICE_BANDS] + [None]
    assert [mod.horizon_band(h * 3600) for h in (0, 12, 48, 168, 169)] == [None] + [
        h[2] for h in mod.HORIZONS
    ] + [None]
    ev = mod.IndependentEventFeed.evaluate(M, "22", 0.85, NOW, [])
    assert ev["p_lower"] is ev["p_estimate"] is None and not ev["allowed"]


def test_fill_price_uses_last_print_known_at_fixed_anchor_even_if_lower_price():
    market = historic()
    anchor = market["end"] - 6 * mod.HOUR
    rows = page(
        trade(anchor + 20, 0.98),
        trade(anchor, 0.79),
        trade(anchor - 1, 0.89),
        trade(anchor - 3800, 0.91),
    )
    best, _, done, _ = mod.collect_page(market, rows, {})
    assert done and mod.points(market, best, 0) == []
    both = page(trade(anchor, 0.85), trade(anchor - 2, 0.90, token="22"))
    samples = mod.points(market, mod.collect_page(market, both, {})[0], 0)
    assert {(s["side"], s["win"], s["price"]) for s in samples} == {
        ("Yes", True, 0.85),
        ("No", False, 0.9),
    }


def test_incomplete_block_not_published_until_next_page_and_canonical_tie_breaking():
    market = historic()
    anchor = market["end"] - 6 * mod.HOUR
    first, _, done, cut = mod.collect_page(
        market, page(trade(anchor, 0.83, tx="b"), more=True), {}
    )
    assert not done and mod.points(market, first, cut) == []
    last = mod.collect_page(
        market, page(trade(anchor, 0.87, tx="a"), trade(anchor - 3601, 0.85)), first
    )
    assert mod.points(market, last[0], 0)[0]["price"] == 0.87
    with pytest.raises(ValueError):
        mod.collect_page(market, page(trade(anchor, 0.90), trade(anchor + 1, 0.91)), {})
    with pytest.raises(ValueError):
        mod.collect_page(market, page(trade(anchor, side="SELL")), {})
    with pytest.raises(ValueError):
        mod.collect_page(
            market, page(trade(anchor, condition_id=COND.replace("a", "b"))), {}
        )


def test_schedule_requires_binary_official_nonvoid_and_handle_early_close():
    end = M["end"]
    t = end + 5 * mod.DAY
    valid = gamma(
        closed=True,
        umaResolutionStatus="resolved",
        outcomePrices='["0","1"]',
        closedTime=mod.utc(end + 10).isoformat(),
    )
    assert mod.schedule(valid, "政治", t)["payouts"] == {"11": 0.0, "22": 1.0}
    for override in [
        {"umaResolutionStatus": "proposed"},
        {"closed": False},
        {"outcomePrices": '["0.5","0.5"]'},
        {"closedTime": mod.utc(t + 1).isoformat()},
        {"closedTime": mod.utc(end - 5 * mod.DAY).isoformat()},
    ]:
        assert mod.schedule({**valid, **override}, "政治", t) is None
    with pytest.raises(ValueError):
        mod.schedule({**valid, "outcomes": '["Trump","Biden"]'}, "政治", t)


def test_restart_resumes_full_market_only_tape_no_wallet_no_datetime_filters(
    tmp_path, monkeypatch
):
    m = historic({**M, "end": NOW - 3600})
    anchor = m["end"] - 6 * mod.HOUR
    path = tmp_path / "history.sqlite3"
    feed = mod.IndependentEventFeed(path)
    with feed.db:
        feed.db.execute(
            "INSERT INTO event_jobs VALUES(?,?,?,NULL,'{}',0,0,?)",
            (m["category"], m["event"], json.dumps(m), 2**62),
        )
    monkeypatch.setattr(mod.IndependentEventFeed, "_enqueue", lambda *args: None)
    calls = []

    def official(url, params):
        assert url == mod.TAPE + "/trades" and not {"user", "start", "end"} & set(
            params
        )
        assert (
            params["side"] == "BUY"
            and params["taker_only"] == "true"
            and params["condition"] == COND
        )
        calls.append(params.get("cursor"))
        return (
            page(trade(anchor, 0.89, tx="c"), more=True)
            if "cursor" not in params
            else page(trade(anchor - 30, 0.88))
        )

    monkeypatch.setattr(mod, "public_json", official)
    assert feed.refresh_history(NOW) == []
    feed.close()
    feed = mod.IndependentEventFeed(path)
    try:
        points = feed.refresh_history(NOW + 1)
        assert len(points) == 1 and points[0]["price"] == 0.89
        assert feed.refresh_history(NOW + 10) == points and calls == [None, "next"]
    finally:
        feed.close()


def test_discovery_requires_actual_binary_live_market_and_deduplicates_parents(
    monkeypatch,
):
    f = mod.IndependentEventFeed()
    raws = [
        gamma(closed=True),
        gamma(acceptingOrders=False),
        gamma(outcomes='["Red","Blue"]'),
        gamma(),
        gamma(),
    ]
    monkeypatch.setattr(f, "_catalog", lambda *args: raws)
    try:
        markets = f.discover(NOW)
        assert len(markets) == 1 and markets[0]["event"] == M["event"]
        assert markets[0]["tokens"] == ["11", "22"] and markets[0]["indicative"] == [
            0.85,
            0.15,
        ]
    finally:
        f.close()


def test_depth_fee_and_official_resolution_do_not_use_profile_or_outcome_guess(
    monkeypatch,
):
    f = mod.IndependentEventFeed()
    now = mod.time.time_ns() // 1_000_000
    state = {
        "asset_id": "11",
        "market": COND,
        "timestamp": now,
        "bids": [{"price": ".81", "size": "10"}],
        "asks": [{"price": ".84", "size": "5"}],
        "tick_size": ".01",
        "min_order_size": "5",
    }
    calls = []

    def public(url, params=None):
        calls.append(url)
        if "/clob-markets/" in url:
            return {
                "c": COND,
                "ao": True,
                "t": [{"t": "11", "o": "Yes"}, {"t": "22", "o": "No"}],
                "fd": {"r": 0.02, "e": 1},
            }
        if url.endswith("/book"):
            assert params == {"token_id": "11"}
            return state
        if "/markets/slug/" in url:
            return gamma(
                closed=True,
                umaResolutionStatus="resolved",
                outcomePrices='["0.5","0.5"]',
            )
        pytest.fail(url)

    monkeypatch.setattr(mod, "public_json", public)
    try:
        book = f.book({**M, "feesEnabled": True}, "11")
        assert (
            book["asks"] == [(0.84, 5)]
            and book["fee_rate"] == 0.02
            and book["min_size"] == 5
        )
        state["timestamp"] -= 120_000
        with pytest.raises(ValueError, match="过期"):
            f.book({**M, "feesEnabled": True}, "11")
        assert f.resolution(M) == {"11": 0.5, "22": 0.5}
        assert sum("/clob-markets/" in u for u in calls) == 1
    finally:
        f.close()


def test_partial_public_catalog_failure_does_not_hide_other_categories(monkeypatch):
    f = mod.IndependentEventFeed()

    def catalog(cat, *args):
        if cat[0] == 2:
            raise OSError("public feed timeout")
        return [gamma()]

    monkeypatch.setattr(f, "_catalog", catalog)
    try:
        assert len(f.discover(NOW)) == 1 and len(f.discovery_errors) == 1
    finally:
        f.close()


def test_discovery_rotates_competing_families_and_in_range_siblings(monkeypatch):
    feed = mod.IndependentEventFeed()

    def raw(number, event, px):
        market = {**M, "condition": f"0x{number:064x}", "event": event, "slug": f"q-{number}"}
        return gamma(market, outcomePrices=json.dumps([px, 1 - px]))

    # Volume order would permanently consume the first four slots. One of
    # those parents has a second contract whose reference is in range.
    rows = [
        raw(1, "balanced", .52),
        raw(2, "nested", .55),
        raw(3, "nested", .85),
        raw(4, "nested", .82),
        *(raw(i, f"e-{i}", .90) for i in range(5, 10)),
    ]

    def catalog(cat, *args):
        return rows if cat[0] in (2, 1) else []

    monkeypatch.setattr(feed, "_catalog", catalog)
    try:
        scans = [feed.discover(NOW + step * 60) for step in range(4)]
        for scan in scans:
            assert len(scan) == len({m["event"] for m in scan}) == 4
            assert all(m["category"] == "政治" for m in scan)
            assert all(max(m["indicative"]) >= .80 for m in scan)
        slugs = {m["slug"] for scan in scans for m in scan}
        assert slugs == {"q-3", "q-4", *(f"q-{i}" for i in range(5, 10))}
        assert scans[0][0]["slug"] == "q-3"
        assert {m["event"] for m in scans[0]} != {m["event"] for m in scans[1]}
    finally:
        feed.close()


def test_off_band_catalog_hints_can_still_receive_a_live_book_check(monkeypatch):
    feed = mod.IndependentEventFeed()
    monkeypatch.setattr(feed, "_catalog", lambda *args: [gamma(outcomePrices='["0.5","0.5"]')])
    try:
        assert [m["event"] for m in feed.discover(NOW)] == [M["event"]]
    finally:
        feed.close()


def test_target_priority_uses_anchor_evidence_and_not_final_outcome():
    m = historic()
    anchor = m["end"] - 24 * mod.HOUR
    need = {"category": m["category"], "side": "No", "price_band": mod.price_band(.85),
            "horizon_band": mod.horizon_band(24 * mod.HOUR), "events": 1}

    def rank(raw, cutoff, best=None):
        row = (m["category"], m["event"], json.dumps(raw), None, json.dumps(best or {}), NOW, 0, cutoff)
        return mod.IndependentEventFeed._target_rank(row, [need])

    for swapped in (m, {**m, "payouts": {"11": 0., "22": 1.}}):
        assert rank(swapped, 2**62) == 1
        assert rank(swapped, anchor, {"22/24": [anchor, "tx", .85]}) == 2
        assert rank(swapped, anchor, {"22/24": [anchor, "tx", .95]}) == 0
        assert rank(swapped, anchor-1, {"22/24": [anchor, "tx", .85]}) == 0
        assert rank(swapped, anchor-4000) == 0
        assert rank({**swapped, "opened": anchor+1}, 2**62) == 0


def test_targeted_pages_add_to_general_rotation(tmp_path, monkeypatch):
    feed = mod.IndependentEventFeed(tmp_path / "h.db")
    historic_market = historic({**M, "end": NOW-100})
    cohorts = [{"category": "政治", "side": "No", "price_band": mod.price_band(.85),
                "horizon_band": mod.horizon_band(24*mod.HOUR), "events": 1}]
    seen = []
    with feed.db:
        for i in range(20):
            cat = "经济" if i < 8 else "政治"
            m = {**historic_market, "category": cat, "event": f"e{i}"}
            feed.db.execute("INSERT INTO event_jobs VALUES(?,?,?,NULL,'{}',0,0,?)",
                            (cat,m["event"],json.dumps(m),2**62))
    monkeypatch.setattr(feed, "_enqueue", lambda *_: None)
    def history(job):
        cat, event = job[:2]
        seen.append((cat,event))
        return cat,event,None,{},True,0
    monkeypatch.setattr(feed, "_history_page", history)
    try:
        feed.refresh_history(NOW, cohorts)
        assert sum(c=="经济" for c,_ in seen)==8 and sum(c=="政治" for c,_ in seen)==8
        assert len(set(seen)) == 16
        assert feed.history_focus["extra_pages"] == 8
    finally:
        feed.close()
