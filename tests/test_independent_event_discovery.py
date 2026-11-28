"""Coverage of open multi-page market discovery with bounded quote budgets."""
import json

from polybot2other import independent_event_feed as feedlib


NOW = 1_795_800_000


def market(number, price, parent=None):
    return {
        "question": f"Market {number}", "slug": f"m-{number}",
        "conditionId": f"0x{number:064x}", "events": [{"slug": parent or f"event-{number}"}],
        "clobTokenIds": json.dumps([str(2 * number), str(2 * number + 1)]),
        "outcomes": '["Yes","No"]', "outcomePrices": json.dumps([price, 1-price]),
        "endDate": feedlib.utc(NOW + 86400).isoformat(),
        "closed": False, "acceptingOrders": True,
    }


def test_keeps_all_front_pages_and_rotates_exactly_one_full_category_into_later_pages(monkeypatch):
    cats = ((2,"政治"), (1,"体育"), (74,"科学"))
    monkeypatch.setattr(feedlib, "CATEGORIES", cats)
    feed = feedlib.IndependentEventFeed()
    requests = []
    size = feedlib.OPEN_PAGE_SIZE

    def page(cat, closed, start, end, offset=0):
        requests.append((cat[1], offset))
        if cat[1] == "科学":
            return [market(1, .83)]
        base = (1000 if cat[1] == "政治" else 2000) + offset
        # Sports has only one extra page. Politics also has a full second page.
        nrows = 5 if cat[1] == "体育" and offset else size
        return [market(base+i, .85 if (offset or i % 2) else .995) for i in range(nrows)]

    monkeypatch.setattr(feed, "_catalog", page)
    expected = [("政治",size), ("体育",size), ("政治",size*2), ("体育",size), ("政治",size)]
    try:
        visited = []
        for i, extra in enumerate(expected):
            requests.clear()
            all_markets = feed.discover(NOW+i*60)
            assert len(requests) == len(cats)+1
            assert set(requests) == {(c[1], 0) for c in cats} | {extra}
            assert len({m["event"] for m in all_markets}) == len(all_markets)
            for name in ("政治","体育"):
                selected = [m for m in all_markets if m["category"] == name]
                assert len(selected) == 4
                assert sum(.80 <= max(m["indicative"]) < .97 for m in selected) >= 2
                assert any(max(m["indicative"]) >= .97 for m in selected)
            extra_base = (1000 if extra[0] == "政治" else 2000) + extra[1]
            deep = {m["slug"] for m in all_markets
                    if extra_base <= int(m["slug"][2:]) < extra_base+size}
            assert deep
            visited.append(deep)
        # On return to page 2, earlier deep-page opportunities remain in the rotation.
        assert visited[0].isdisjoint(visited[-1])
    finally:
        feed.close()


def test_failed_extra_page_keeps_known_candidates_retries_and_preserves_original_owner(monkeypatch):
    cats = ((2,"政治"), (1,"体育"))
    monkeypatch.setattr(feedlib, "CATEGORIES", cats)
    feed = feedlib.IndependentEventFeed()
    calls = []
    def page(cat, closed, start, end, offset=0):
        if not offset:
            if cat[1] == "体育":
                return [market(998, .85, "shared-parent")]
            return [market(100+i, .99) for i in range(feedlib.OPEN_PAGE_SIZE)]
        calls.append(offset)
        if len(calls) == 1:
            raise OSError("timeout")
        return [market(899, .83, "shared-parent"), market(888, .85)]
    monkeypatch.setattr(feed, "_catalog", page)
    try:
        selected = feed.discover(NOW)
        assert {m["category"] for m in selected} == {"政治", "体育"}
        assert len(selected) == 5 and feed.discovery_errors
        selected = feed.discover(NOW+60)
        assert not feed.discovery_errors
        assert calls == [feedlib.OPEN_PAGE_SIZE]*2
        assert "m-888" in {m["slug"] for m in selected}
        assert [m["category"] for m in selected if m["event"] == "shared-parent"] == ["体育"]
    finally:
        feed.close()
