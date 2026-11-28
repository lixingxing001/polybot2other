from contextlib import closing

import pytest

from polybot2other.independent_event_feed import (
    EDGE, FOCUS_SAMPLE_LIMIT, HOUR, IndependentEventFeed, lower_bound, minimum_samples, price_band,
)
from polybot2other.independent_event_paper import EventWorker


NOW = 1_795_800_000
MARKET = {
    "category": "政治", "end": NOW + 24 * HOUR, "tokens": ["a", "b"],
    "outcomes": ["Yes", "No"], "event": "active",
}


@pytest.mark.parametrize("cost,total", [
    (.80, 20), (.97, 94), (.9904945490584738, 358), (.995, 900), (.998, None), (.999, None),
])
def test_minimum_is_strict_wilson_all_win_count_at_executable_cost(cost, total):
    assert minimum_samples(cost) == total
    if total is not None:
        assert lower_bound(total, total) > cost + EDGE
        if total > 20:
            assert lower_bound(total-1, total-1) <= cost + EDGE


def test_main_rule_stays_strict_and_explains_reachable_sample_gap():
    cost = .9904945490584738
    samples = [dict(event=str(i), condition=str(i), token="b", side="No", category="政治",
                    at=NOW-(i%5+1)*7*24*HOUR, anchor=NOW-1000, closed=NOW-100, verified_at=NOW,
                    price_band="99–<100¢", horizon_band="12–48小时", win=True)
               for i in range(358)]
    run = IndependentEventFeed.evaluate
    before = run(MARKET, "b", cost, NOW, samples[:34], quote_price=.99)
    assert not before["allowed"] and before["all_win_min_samples"] == 358
    assert before["all_win_sample_gap"] == 324 and "至少还差 324" in before["reason"]
    assert not run(MARKET, "b", cost, NOW, samples[:-1], quote_price=.99)["allowed"]
    assert run(MARKET, "b", cost, NOW, samples, quote_price=.99)["allowed"]
    samples[8]["win"] = False
    assert not run(MARKET, "b", cost, NOW, samples, quote_price=.99)["allowed"]
    excess = run(MARKET, "b", .99799999999, NOW, samples, quote_price=.997)
    assert excess["all_win_min_samples"] is None and "超过 10,000" in excess["reason"]
    impossible = run(MARKET, "b", .998, NOW, samples, quote_price=.997)
    assert not impossible["allowed"] and "100%" in impossible["reason"]


def test_directed_schedule_uses_cost_and_distance_without_historical_winners(monkeypatch):
    def row(category, event, cost, count, weeks=4):
        return dict(category=category, event=event, at=NOW*1000, side="No",
                    end=NOW+24*HOUR, n=count, weeks=weeks, effective_price=cost,
                    price_band=price_band(cost), horizon_band="12–48小时")

    with closing(EventWorker(None, None)) as w, closing(IndependentEventFeed()) as feed:
        entries = [row("政治", "near", .84, 19), row("政治", "near", .84, 19),
                   row("经济", "far", .9904945490584738, 34), row("科学", "never", .998, 100),
                   row("科技", "unwieldy", .99799, 10), row("体育", "ready", .84, 30),
                   row("国际", "week-gap", .84, 30, weeks=1)]
        assert minimum_samples(.99799) > FOCUS_SAMPLE_LIMIT
        for i, r in enumerate(entries):
            w.sample_requests[(str(i), "b")] = r
        needs = w.history_needs(NOW*1000)
        assert [(n["category"],n["sample_gap"],n["events"]) for n in needs] == [
            ("政治",1,1), ("国际",2,1), ("经济",324,1),
        ]
        for r in entries:
            r.update(wins=0, edge=-1, p_lower=0, decision="SKIP")
        assert w.history_needs(NOW*1000) == needs
        feed.db.execute("INSERT INTO event_state VALUES('focus-last-政治',?)", (NOW-1,))
        slots = []
        monkeypatch.setattr(feed, "_enqueue", lambda now, turn: slots.append(turn))
        feed.refresh_history(NOW, needs)
        assert feed.history_focus["category"] == "政治"
        assert len(slots) == 3   # the regular two category scans plus one focused scan
