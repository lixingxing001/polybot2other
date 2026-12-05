import http.client
import json
from http.server import ThreadingHTTPServer
from threading import Event, RLock, Thread
from types import SimpleNamespace

import pytest

from polybot2other import copy_accounts
from polybot2other.copy_market import WALLET
from polybot2other.web import Handler


@pytest.fixture
def endpoint(monkeypatch, tmp_path):
    runner = SimpleNamespace(_lock=RLock(), _order_lock=RLock(), _stop=Event(), wallet={}, open_orders_at=0,
                             path=tmp_path, exchange=SimpleNamespace(identity="test-wallet"), geo={},
                             control_token="unit-test", _access_block=lambda **kw: None)
    monkeypatch.setattr(copy_accounts, "read_leader", lambda *a, **kw: {})
    runner.copy_live = copy_accounts.CopyAccounts(runner)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.bot = SimpleNamespace(managed_live=runner)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_address, runner.copy_live.member(WALLET).worker
        finally:
            server.shutdown()
            thread.join()


def call(endpoint, method, payload=None, *, suffix=None, **headers):
    address, _ = endpoint
    path = "/api/tsamam-copy/live" + (suffix if suffix is not None else "/settings" if method == "POST" else "")
    c = http.client.HTTPConnection(*address, timeout=3)
    try:
        c.request(method, path, json.dumps(payload) if payload is not None else None, headers)
        response = c.getresponse()
        return response.status, json.load(response)
    finally:
        c.close()


def test_private_switch_off_on_restart_revision_and_scope(endpoint):
    status, view = call(endpoint, "GET")
    assert status == 200 and view["mode"] == "LIVE_COPY" and not view["orders_enabled"]
    headers = {"X-Live-Control":view["control_token"], "Content-Type":"application/json"}
    cmd = {"enabled":True,"revision":0}
    for header in ({"X-Live-Control":"incorrect"}, {"Host":"example.invalid"}, {"Origin":"https://example.invalid"}):
        assert call(endpoint,"POST",cmd,**{**headers,**header})[0] == 403
    for invalid in ({**cmd,"enabled":1},{**cmd,"revision":True},{**cmd,"strategy":"BTC"}):
        assert call(endpoint,"POST",invalid,**headers)[0] == 400
    assert not endpoint[1].status()["orders_enabled"]
    assert call(endpoint,"POST",cmd,**headers)[1]["orders_enabled"] is True
    assert call(endpoint,"POST",cmd,**headers)[0] == 409
    assert call(endpoint,"POST",{"enabled":False,"revision":1},**headers)[1]["orders_enabled"] is False


def test_manual_sell_requires_local_control_and_a_server_quote(endpoint, monkeypatch):
    switch = endpoint[1]
    calls = []

    def preview(token):
        calls.append(("preview", token))
        return {"token":token, "quote_id":"quote-1", "qty":5_000_000}

    def confirm(quote_id):
        calls.append(("confirm", quote_id))
        if quote_id != "quote-1":
            raise ValueError("报价已失效")
        return {"quote_id":quote_id, "state":"PENDING"}

    monkeypatch.setattr(switch, "manual_sell_preview", preview, raising=False)
    monkeypatch.setattr(switch, "manual_sell_confirm", confirm, raising=False)
    headers = {"X-Live-Control":"unit-test", "Content-Type":"application/json"}
    for action, body in (("preview", {"token":"123"}), ("confirm", {"quote_id":"quote-1"})):
        path = "/sell/" + action
        for invalid in ({"Host":"foreign.example"}, {"Origin":"https://foreign.example"},
                        {"X-Live-Control":"invalid"}, {"Content-Type":"text/plain"}):
            assert call(endpoint, "POST", body, suffix=path, **{**headers, **invalid})[0] == 403
        assert call(endpoint, "POST", {**body, "qty":1}, suffix=path, **headers)[0] == 400
    assert not calls
    assert call(endpoint, "POST", {"token":"https://foreign.example"}, suffix="/sell/preview", **headers)[0] == 400
    assert call(endpoint, "POST", {"token":"123"}, suffix="/sell/preview", **headers)[1]["quote_id"] == "quote-1"
    assert calls == [("preview", "123")]
    assert call(endpoint, "POST", {"quote_id":"expired"}, suffix="/sell/confirm", **headers)[0] == 409
    assert call(endpoint, "POST", {"quote_id":"quote-1"}, suffix="/sell/confirm", **headers)[1]["state"] == "PENDING"
    assert not switch.status()["orders_enabled"]


def test_register_is_idempotent_scopes_controls_and_sales(endpoint, monkeypatch):
    wallet = "0x" + "12"*20
    headers = {"X-Live-Control": "unit-test", "Content-Type": "application/json"}
    monkeypatch.setattr(copy_accounts, "register_source", lambda ref: (wallet, "New source"))
    for _ in range(2):
        assert call(endpoint, "POST", {"account": "@new"}, suffix="/accounts", **headers) == (
            200, {"leader": wallet, "leader_name": "New source"})
    view = call(endpoint, "GET", suffix="?leader=" + wallet)[1]
    assert len(view["accounts"]) == 2 and view["orders_enabled"] is False
    cmd = {"leader": wallet, "revision": 0, "enabled": True}
    assert call(endpoint, "POST", cmd, **headers)[1]["orders_enabled"] is True
    assert not endpoint[1].status()["orders_enabled"]
    assert call(endpoint, "GET", suffix="?leader=unknown")[0] == 400
    worker = endpoint[1].accounts.member(wallet).worker
    monkeypatch.setattr(worker, "manual_sell_preview", lambda token: {"quote_id":"other", "token":token})
    monkeypatch.setattr(worker, "manual_sell_confirm", lambda value: {"quote_id":value, "token":"123"})
    for action, body in (("preview", {"token":"123"}), ("confirm", {"quote_id":"other"})):
        status, result = call(endpoint, "POST", {**body,"leader":wallet}, suffix="/sell/"+action, **headers)
        assert status == 200 and result["leader"] == wallet and result["quote_id"] == "other"
