from http import HTTPStatus
from unittest.mock import Mock

import pytest

from polybot2other.web import Handler


@pytest.mark.parametrize("method", ["do_HEAD", "do_GET", "do_POST"])
@pytest.mark.parametrize("route", [
    "/api/split-r1", "/api/split-r1/settings", "/api/twap-r1", "/api/twap-r2", "/api/twap-r2/settings",
    "/api/james-paper", "/api/tail-r1", "/api/tail-r1/quotes", "/api/tail-r1/monthly",
    "/api/tail-r1/intraday", "/api/tail-r1/intraday/decision?cut=300", "/api/tail-r1/intraday/quotes",
    "/api/tail-r1/live", "/api/tail-r1/live/settings",
])
def test_retired_strategy_routes_have_no_read_or_write_entry(method, route):
    handler = object.__new__(Handler)
    handler.path = route
    handler.send_error = Mock()
    getattr(handler, method)()
    handler.send_error.assert_called_once_with(HTTPStatus.NOT_FOUND, "Not Found")
