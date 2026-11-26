import io
import json
from email.message import Message
from http import HTTPStatus
from unittest.mock import Mock, patch

import pytest

from polybot2other.web import Handler


def read_route(path, body, mime="application/json", *, head=False, status=200):
    reader = object.__new__(Handler)
    reader.path = path
    reader._send_json = Mock()
    reader._send_error_json = Mock()
    headers = Message()
    headers["Content-Type"] = mime
    response = io.BytesIO(body)
    response.status = status
    response.headers = headers
    with patch("polybot2other.web.HTTPConnection") as connect:
        connection = connect.return_value
        connection.getresponse.return_value = response
        reader._public_paper_snapshot(include_body=not head)
        connect.assert_called_once_with("127.0.0.1", 8799, timeout=2)
        connection.close.assert_called_once_with()
    return reader, connection


def test_view_reads_only_fixed_fragment_for_get_and_head():
    for head in (False, True):
        reader, connection = read_route("/api/kelly-r1/view?path=/arbitrary", b"<section></section>",
                                        "text/html; charset=utf-8", head=head)
        connection.request.assert_called_once_with("GET", "/fragment")
        reader._send_json.assert_called_once_with({"html": "<section></section>"}, not head)


def test_status_requires_kelly_strategy_id_and_paper_mode():
    good = {"strategy_id": "KELLY_R1_PAPER_V1", "mode": "PAPER_ONLY"}
    reader, connection = read_route("/api/kelly-r1", json.dumps(good).encode())
    connection.request.assert_called_once_with("GET", "/api/status")
    reader._send_json.assert_called_once_with(good, True)
    for bad in [dict(good, mode="LIVE"), dict(good, strategy_id="another")]:
        reader, _ = read_route("/api/kelly-r1", json.dumps(bad).encode())
        reader._send_error_json.assert_called_once_with(HTTPStatus.SERVICE_UNAVAILABLE, "凯利模拟服务暂不可用", True)


@pytest.mark.parametrize(("mime", "body", "status"), [
    ("text/html", b"", 200),
    ("text/html", b"busy", 503),
    ("text/html", b"x" * (2 * 1024 * 1024 + 1), 200),
    ("application/json", b"{}", 200),
])
def test_failed_view_does_not_return_account_data(mime, body, status):
    reader, _ = read_route("/api/kelly-r1/view", body, mime, status=status)
    reader._send_error_json.assert_called_once_with(HTTPStatus.SERVICE_UNAVAILABLE, "凯利模拟服务暂不可用", True)
    reader._send_json.assert_not_called()
