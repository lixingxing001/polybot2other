import io
import json
from email.message import Message
from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from polybot2other.web import Handler


def request(root, route, command, value=None, *, origin="http://127.0.0.1:18791", control=True):
    h = object.__new__(Handler)
    h.path = route
    h.server = SimpleNamespace(bot=SimpleNamespace(settings=SimpleNamespace(db_path=root / "main.db")))
    h.headers = Message()
    h.headers["Host"] = "127.0.0.1:18791"
    h.headers["Origin"] = origin
    h.headers["Content-Type"] = "application/json"
    if control:
        h.headers["X-EdgePulse-Control"] = "paper-limit"
    body = json.dumps({"limit_usd": value}).encode()
    h.headers["Content-Length"] = str(len(body))
    h.rfile = io.BytesIO(body)
    h.client_address = ("127.0.0.1", 5555)
    h._send_json = Mock()
    h._send_error_json = Mock()
    getattr(h, "do_" + command)()
    return h


@pytest.mark.parametrize("command", ["GET", "HEAD"])
def test_kelly_paper_limit_persists(tmp_path, command):
    (tmp_path / "kelly-observer-public").mkdir()
    route = "/api/kelly-r1/settings"
    def amount():
        data, body = request(tmp_path, route, command)._send_json.call_args.args
        assert body == (command == "GET")
        return data["limit_usd"]
    assert amount() == 10
    request(tmp_path, route, "POST", 8.01)._send_error_json.assert_not_called()
    assert amount() == 8.01


@pytest.mark.parametrize("value", [0, -1, 100.01, 0.001, True, None, "NaN", "Infinity", {}])
def test_invalid_limit_does_not_replace_the_saved_value(tmp_path, value):
    config = tmp_path / "kelly-observer-public" / "settings.json"
    config.parent.mkdir()
    config.write_text('{"limit_usd":13.5}')
    h = request(tmp_path, "/api/kelly-r1/settings", "POST", value)
    assert h._send_error_json.call_args.args[0] == HTTPStatus.BAD_REQUEST
    assert json.loads(config.read_text())["limit_usd"] == 13.5


@pytest.mark.parametrize("origin,control", [("http://other.local", True), ("http://127.0.0.1:18791", False)])
def test_cross_origin_and_simple_form_writes_refused(tmp_path, origin, control):
    h = request(tmp_path, "/api/kelly-r1/settings", "POST", 15, origin=origin, control=control)
    assert h._send_error_json.call_args.args[0] == HTTPStatus.FORBIDDEN
    assert list(tmp_path.iterdir()) == []
