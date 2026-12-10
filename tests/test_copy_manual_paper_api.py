import json
import sqlite3
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from threading import Thread

import pytest

from polybot2other import copy_market, tail_market
from polybot2other.copy_ledger import CopyLedger
from polybot2other.copy_paper import PaperAccounts, StatusHandler
from polybot2other.copy_market import SCALE, WALLET


BASE = "/api/manual-sell/"
HEADERS = {"Content-Type": "application/json", "X-Paper-Action": "manual-sell"}


@pytest.fixture
def api(tmp_path, monkeypatch):
    path = tmp_path / "copy-paper.sqlite3"
    ledger = CopyLedger(path, init=True)
    with closing(ledger.db), ledger.transaction():
        ledger.db.execute(
            """INSERT INTO assets(token,cond,slug,title,outcome,grp)
               VALUES('17','abc','sample','Sample market','No','test')"""
        )
        ledger.position_fill("17", "BUY", 20_000_000, 8_000_000)
    market = {"slug": "sample", "conditionId": "abc", "clobTokenIds": ["16", "17"],
              "outcomes": ["Yes", "No"], "active": True, "closed": False,
              "enableOrderBook": True, "acceptingOrders": True}
    public = {
        "market": market, "age_ms": 0, "calls": [], "price": "0.7",
        "fee": {"c": "abc", "t": [{"t": "17"}], "fd": {"r": "0.05", "e": 1}},
    }

    def get(url, params=None):
        public["calls"].append((url, params))
        if public.get("offline"):
            raise OSError("offline")
        if url == tail_market.GAMMA + "/markets/slug/sample":
            return public["market"]
        if url == tail_market.CLOB + "/clob-markets/abc":
            return public["fee"]
        assert (url, params) == (tail_market.CLOB + "/book", {"token_id": "17"})
        return {"asset_id": "17", "market": "abc", "timestamp": copy_market.now_ms() - public["age_ms"],
                "tick_size": "0.001", "min_order_size": "5",
                "bids": [{"price": public["price"], "size": "10"}], "asks": []}

    monkeypatch.setattr(tail_market, "public_json", get)
    monkeypatch.setattr(copy_market, "public_json", get)
    with ThreadingHTTPServer(("127.0.0.1", 0), StatusHandler) as server:
        server.accounts = PaperAccounts(path)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()

        def request(method, path, body=None, headers=None):
            with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as conn:
                conn.request(method, path, None if body is None else json.dumps(body),
                             headers=HEADERS if headers is None else headers)
                response = conn.getresponse()
                result = response.read()
                if response.getheader("Content-Type", "").startswith("application/json"):
                    result = json.loads(result)
                return response.status, result

        try:
            yield request, public, path
        finally:
            server.shutdown()
            thread.join()


def test_principal_settings_are_scoped_and_never_toggle_paper_or_live(api):
    request, public, _ = api
    headers = {**HEADERS, "X-Paper-Action": "follow-account"}
    peer = "0x" + "42" * 20
    assert request("POST", "/api/accounts", {"leader": peer, "name": "Other"}, headers)[0] == 200
    change = {"leader": peer, "principal": 250_125_001, "revision": 0}
    path = "/api/settings"
    for invalid in (True, -1, 0, 0.5, "1", 1 << 53):
        assert request("POST", path, {**change, "principal": invalid}, headers)[0] == 400
    for invalid in ({"principal": SCALE, "revision": 0}, {**change, "enabled": True}, {**change, "revision": True}):
        assert request("POST", path, invalid, headers)[0] == 400
    assert request("POST", path, change, HEADERS)[0] == 403
    result = request("POST", path, change, headers)
    assert result[0] == 200 and result[1]["leader"] == peer and result[1]["paper_revision"] == 1
    assert request("POST", path, change, headers) == result
    assert request("POST", path, {**change, "principal": SCALE}, headers)[0] == 409
    other = request("GET", "/api/status?leader=" + peer)[1]
    primary = request("GET", "/api/status?leader=" + WALLET)[1]
    assert not other["paper_enabled"] and other["account"]["cash"] == other["rules"]["initial"] == change["principal"]
    assert primary["paper_enabled"] and primary["rules"]["initial"] == 1000*SCALE and primary["paper_revision"] == 0
    assert not public["calls"]


def test_manual_sell_paper_http_preview_confirmation_and_retry(api):
    request, public, path = api
    status, quote = request("POST", BASE + "preview", {"token": "17"})
    assert status == 200 and quote["mode"] == "PAPER_ONLY"
    assert (quote["qty"], quote["fee"], quote["net"], quote["pnl"]) == (
        10_000_000, 105_000, 6_895_000, 2_895_000)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT shares FROM assets").fetchone()[0] == 20_000_000
        assert db.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0
    body = {"quote_id": quote["quote_id"]}
    status, receipt = request("POST", BASE + "confirm", body)
    assert status == 200 and receipt["state"] == "FILLED" and receipt["quote_id"] == quote["quote_id"]
    assert len(public["calls"]) == 6
    public["offline"] = True
    assert request("POST", BASE + "confirm", body) == (200, receipt)
    assert len(public["calls"]) == 6
    status, snapshot = request("GET", "/api/status")
    assert status == 200 and snapshot["account"]["realized"] == 2_895_000
    assert snapshot["holdings"][0]["shares"] == 10_000_000
    assert request("GET", "/api/live-input")[1]["recent"] == []


def test_manual_confirmation_rechecks_market_and_book(api):
    request, public, path = api
    _, quote = request("POST", BASE + "preview", {"token": "17"})
    body = {"quote_id": quote["quote_id"]}
    public["market"]["closed"] = True
    assert request("POST", BASE + "confirm", body)[0] == 409
    public["market"]["closed"] = False
    public["market"]["outcomes"].reverse()
    assert request("POST", BASE + "confirm", body)[0] == 409
    public["market"]["outcomes"].reverse()
    public["market"]["endDate"] = "2020-01-01T00:00:00Z"
    assert request("POST", BASE + "confirm", body)[0] == 409
    del public["market"]["endDate"]
    public["fee"]["c"] = "another-market"
    assert request("POST", BASE + "confirm", body)[0] == 409
    public["fee"]["c"] = "abc"
    public["age_ms"] = 61_000
    assert request("POST", BASE + "confirm", body)[0] == 409
    public["age_ms"] = 0
    public["price"] = "0.65"
    assert request("POST", BASE + "confirm", body)[0] == 409
    public["offline"] = True
    assert request("POST", BASE + "confirm", body)[0] == 503
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0
        assert db.execute("SELECT shares FROM assets").fetchone()[0] == 20_000_000


def test_only_internal_json_requests_can_operate_on_held_tokens(api):
    request, public, _ = api
    path = BASE + "preview"
    body = {"token": "17"}
    assert request("GET", path)[0] == 404
    assert request("POST", "/api/status", body)[0] == 404
    assert request("POST", path, body, {})[0] == 403
    for extra in ({"Origin": "https://other.example"}, {"Host": "other.example"},
                  {"Sec-Fetch-Site": "cross-site"}):
        assert request("POST", path, body, HEADERS | extra)[0] == 403
    assert request("POST", path, body, HEADERS | {"Content-Type": "text/plain"})[0] == 400
    assert request("POST", path, body | {"price": 0.1})[0] == 400
    assert request("POST", BASE + "confirm", body)[0] == 400
    assert request("POST", BASE + "confirm", {"quote_id": "0" * 32})[0] == 409
    assert request("POST", path, {"token": "99"})[0] == 409
    assert not public["calls"]
