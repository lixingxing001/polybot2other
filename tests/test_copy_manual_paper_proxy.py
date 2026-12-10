import http.client
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from polybot2other.web import Handler


@contextmanager
def running(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            thread.join()


def test_paper_controls_route_only_to_isolated_paper_worker(monkeypatch):
    forwards = []

    class Worker(BaseHTTPRequestHandler):
        def do_GET(self):
            self.reply(200, {"strategy": "TSAMAM_COPY_PAPER_V1", "mode": "PAPER_ONLY"})

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            forwards.append((self.path, data, dict(self.headers)))
            if "principal" in data:
                return self.reply(200, {"mode": "PAPER_ONLY", "leader": data["leader"],
                                         "principal": data["principal"], "paper_revision": data["revision"] + 1})
            if data.get("quote_id") == "e" * 32:
                return self.reply(409, {"error": "报价过期"})
            self.reply(200, {"mode": "PAPER_ONLY", "quote_id": "a" * 32})

        def reply(self, status, payload):
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

    with running(ThreadingHTTPServer(("127.0.0.1", 0), Worker)) as (_, port):
        route = "/api/tsamam-copy"
        monkeypatch.setitem(Handler._public_paper_routes, route, ("TSAMAM_COPY_PAPER_V1", port, "/api/status"))
        dashboard = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        dashboard.tsamam_paper_control_token = "local-paper-test"
        with running(dashboard) as addr:
            def call(method, suffix="", data=None, **headers):
                conn = http.client.HTTPConnection(*addr, timeout=2)
                try:
                    conn.request(method, route + suffix, json.dumps(data) if data else None, headers)
                    resp = conn.getresponse()
                    return resp.status, json.load(resp)
                finally:
                    conn.close()

            status, view = call("GET")
            assert status == 200
            headers = {"Content-Type": "application/json", "X-Paper-Control": view["paper_control_token"]}
            preview, confirm = "/paper/sell/preview", "/paper/sell/confirm"
            for foreign in ({"Origin": "https://elsewhere.invalid"}, {"Sec-Fetch-Site": "cross-site"},
                            {"Host": "foreign.invalid"}):
                assert "paper_control_token" not in call("GET", **foreign)[1]
                assert call("POST", preview, {"token": "123"}, **headers, **foreign)[0] == 403
            assert call("POST", preview, {"token": "123"}, **{"X-Live-Control": "unit", "Content-Type": "application/json"})[0] == 403
            for invalid in ({"token": []}, {"token": "x"}, {"token": str(2**256)}, {"token": "123", "qty": 20}):
                assert call("POST", preview, invalid, **headers)[0] == 400
            assert not forwards
            assert call("POST", preview, {"token": "123"}, **headers)[1]["quote_id"] == "a" * 32
            assert call("POST", confirm, {"quote_id": "e" * 32}, **headers) == (409, {"error": "报价过期"})
            assert call("POST", confirm, {"quote_id": "a" * 32}, **headers)[0] == 200
            assert [f[0] for f in forwards] == ["/api/manual-sell/preview", "/api/manual-sell/confirm", "/api/manual-sell/confirm"]
            for _, _, fields in forwards:
                assert fields["X-Paper-Action"] == "manual-sell"
                assert "X-Paper-Control" not in fields and "X-Live-Control" not in fields
            change = {"leader": "0x" + "12"*20, "revision": 3, "principal": 1200_000_000}
            assert call("POST", "/paper/settings", change)[0] == 403
            assert call("POST", "/paper/settings", {**change, "enabled": False}, **headers)[0] == 400
            assert call("POST", "/paper/settings", change, **headers)[1]["principal"] == change["principal"]
            assert len(forwards) == 4 and forwards[-1][:2] == ("/api/settings", change)
            assert forwards[-1][2]["X-Paper-Action"] == "follow-account"
