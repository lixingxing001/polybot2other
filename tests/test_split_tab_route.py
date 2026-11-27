import json
import time
from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from polybot2other.web import Handler


@pytest.mark.parametrize("head", [False, True])
def test_split_route_only_reads_identified_snapshot(tmp_path, head):
    h = object.__new__(Handler)
    h.server = SimpleNamespace(bot=SimpleNamespace(settings=SimpleNamespace(db_path=tmp_path / "main.sqlite")))
    h.path = "/api/split-r1"
    h._send_json = Mock()
    h._send_error_json = Mock()
    send = h.do_HEAD if head else h.do_GET
    dest = tmp_path / "split-paper-public" / "status.json"
    dest.parent.mkdir()
    data = {"mode": "PAPER_ONLY", "strategy_id": "ARCSINE_SPLIT_PAPER_V1",
            "accounts": [{"id": "copy"}, {"id": "split"}], "health": {}, "as_of": time.time()}
    for invalid in (None, b"{}", json.dumps(dict(data, mode="LIVE")).encode(),
                    json.dumps(dict(data, accounts=[{"id": "split"}])).encode(), b"x" * 524289):
        if invalid is not None:
            dest.write_bytes(invalid)
        send()
        assert h._send_error_json.call_args.args[0] == HTTPStatus.SERVICE_UNAVAILABLE
        assert h._send_error_json.call_args.args[-1] is not head
        h._send_json.assert_not_called()
    for snapshot, stale in ((data, False), (dict(data, as_of=time.time() - 90), True)):
        dest.write_text(json.dumps(snapshot))
        send()
        h._send_json.assert_called_with(dict(snapshot, stale=stale), not head)
