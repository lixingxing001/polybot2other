import http.client
import json
from http.server import ThreadingHTTPServer
from threading import RLock, Thread
from types import SimpleNamespace

import pytest

from polybot2other import copy_live
from polybot2other.web import Handler


class Switch:
    def __init__(self):
        self.enabled = False
        self.revision = 0

    def status(self):
        return {"orders_enabled": self.enabled, "revision": self.revision}

    def set_enabled(self, enabled, *, expected_revision):
        if self.revision != expected_revision:
            raise ValueError("设置已更新")
        self.enabled = enabled
        self.revision += 1


@pytest.fixture
def endpoint(monkeypatch):
    runner = SimpleNamespace(copy_live=Switch(), _lock=RLock(), wallet={}, open_orders_at=0,
                             geo={}, control_token="unit-test", _access_block=lambda **kw: None)
    monkeypatch.setattr(copy_live, "read_leader", lambda path: {})
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.bot = SimpleNamespace(managed_live=runner)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_address, runner.copy_live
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
    assert not endpoint[1].enabled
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
    assert not switch.enabled
