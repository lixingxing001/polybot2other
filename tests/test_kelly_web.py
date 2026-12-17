"""Read-only Kelly UI tests: no market, wallet, credentials or server deployment."""
from copy import deepcopy
import http.client
import json
import threading
from unittest.mock import Mock

import pytest

from polybot2other.kelly_web import fragment, page, serve


def snapshot_fixture():
    prediction = {
        "ready": False, "reason": "概率样本不足", "bucket": "MAIN:Up:0.6:early",
        "raw_score": .66, "p_est": .61, "p_conservative": .52, "time_left": 220,
        "training": {"markets": 40, "blocks": 9, "span_seconds": 72000},
        "validation": {"markets": 10, "blocks": 4, "brier_est": .22,
                       "brier_raw": .23, "calibration_gap": .04},
    }
    return {
        "strategy_id": "KELLY_R1_PAPER_V1", "name": "KELLY-R1 · 凯利稳健版",
        "mode": "PAPER_ONLY", "live_enabled": False, "state": "observing",
        "as_of": 1795708800, "start_at": 1795708500,
        "config_id": "fixture-config", "feed": {"ready": False}, "errors": {},
        "model": {"observations": 50, "settled": 40, "last_prediction": prediction,
                  "policy": {"min_training_markets": 60, "min_training_blocks": 12,
                             "min_training_span_seconds": 86400,
                             "min_validation_markets": 30, "min_validation_blocks": 8}},
        "latest_opportunity": {"signal": {"side": "Up", "confidence": .66},
                               "probability": prediction, "quote_cost": .55},
        "accounts": [
            {"key": key, "label": label, "initial_balance": 1000, "cash_balance": 995,
             "realized_pnl": pnl, "open_cost": 5, "trade_count": 2, "settled_rounds": 1,
             "wins": 1, "win_rate": 100, "max_drawdown": 2, "worst_day_pnl": -2,
             "execution": {"counts": {"FILLED": 1}, "last_event": {"message": "等待结算"},
                           "unknown_order_count": 0}, "risk": {},
             "sizing": {"amount": 5, "used_fraction": .005, "effective_cost": .55,
                        "fraction": fraction, "reason": "等待共同机会"}}
            for key, label, fraction, pnl in (("FIXED", "固定小仓位", None, 2),
                                              ("K010", "0.1 凯利", .1, -1),
                                              ("K025", "0.25 凯利", .25, 0))
        ],
        "comparison": {"opportunities": 10, "qualified_opportunities": 9,
                       "complete_opportunities": 8, "incomplete_opportunities": 1,
                       "rows": [{"key": "FIXED", "label": "固定小仓位", "pnl": 1.25,
                                 "settled_trades": 7, "win_rate": 57.142857,
                                 "no_entry": 1, "drawdown": 3, "worst_day_pnl": -.5}],
                       "note": "实际成交独立计算，资金与收益不能相加。"},
    }


def test_page_shows_actual_metrics_and_distinguishes_score_from_probability():
    html = page(snapshot_fixture())
    assert "KELLY-R1" in html and "凯利稳健版" in html
    assert "66.00%" in html and "61.00%" in html and "52.00%" in html
    assert "100.00%" in html  # Account win rate is 0..100.
    assert "不是经过校准的胜率" in html
    assert "$0.55" in html
    assert 'class="positive">+$2.00' in html
    assert 'class="negative">−$1.00' in html
    assert "最大已实现回撤" in html and "最差一天净盈亏" in html
    assert "不能相加" in html and "未连接实盘下单" in html
    assert "20.0 小时" in html


def test_missing_statistics_stay_missing_instead_of_inventing_zero_winrate():
    data = snapshot_fixture()
    data["latest_opportunity"] = {}
    data["model"] = {}
    data["comparison"] = {}
    for account in data["accounts"]:
        account.update(win_rate=None, settled_rounds=0, realized_pnl=0)
        account["sizing"] = {}
    html = fragment(data)
    assert "0.00%" not in html
    assert "<td>—</td>" in html
    assert "等待首个有效信号" in html
    assert "概率已通过" not in html


def test_common_opportunity_subset_is_distinct_from_actual_ledger_totals():
    html = fragment(snapshot_fixture())
    assert "相同机会对照" in html and "三个账户实际结果" in html
    assert "三账户完整证据交集" in html
    assert "概率已过门机会" in html and "待结算 / 缺少证据" in html
    assert "+$1.25" in html and "+$2.00" in html
    assert "57.14%" in html
    assert "确认未入场" in html


def test_pullback_shadow_renders_only_the_new_snapshot_and_pairs():
    data = snapshot_fixture()
    assert "到价重估 · 前向模拟" not in fragment(data)
    data["pullback_shadow"] = {
        "candidates": 46, "labeled": 44, "comparable": 6, "no_evidence": 2,
        "start_at": data["start_at"], "max_budget": 5, "rows": [
            {"label": "首报概率", "settled_trades": 5, "win_rate": 60, "realized_pnl": 2.12,
             "max_drawdown": 3.5},
            {"label": "到价重估", "settled_trades": 0, "win_rate": None, "realized_pnl": 0,
             "max_drawdown": 0}
        ],
        "latest": {"side": "Down", "at": data["as_of"], "origin_p": .7, "p_conservative": .49,
                   "training_markets": 34, "validation_markets": 17, "reason": '<img src=x>'},
    }
    panel = fragment(data).split('<section class="panel" aria-label="到价重估对照">')[1].split('</section>')[0]
    assert '同额已结配对</span><strong>6</strong>' in panel
    assert '缺少成交证据</span><strong>2</strong>' in panel
    assert '单笔最高 $5.00' in panel
    assert '<td>60.00%</td>' in panel and '+$2.12' in panel and '$3.50' in panel
    assert '<td>0</td><td>—</td><td><span class="muted">$0.00</span>' in panel
    assert '看跌' in panel and '到价保守概率 49.00%' in panel
    assert '前向验证 17 场' in panel and '&lt;img src=x&gt;' in panel and '<img' not in panel


def test_pullback_shadow_without_comparable_outcomes_displays_learning_status():
    data = snapshot_fixture()
    data["pullback_shadow"] = {"candidates": 12, "labeled": 11, "comparable": 0, "no_evidence": 1,
                               "rows": [{"label": "首报概率", "settled_trades": 0, "win_rate": None,
                                         "realized_pnl": 0, "max_drawdown": 0}]}
    panel = fragment(data).split('<section class="panel" aria-label="到价重估对照">')[1].split('</section>')[0]
    assert '尚无已结配对样本，暂时无法判断重估效果' in panel
    assert '首报概率</th><td>0</td><td>—</td><td>—</td><td>—</td>' in panel
    assert '$0.00' not in panel


def test_execution_nested_attempt_exposes_actual_sizing_and_skip_reason():
    data = snapshot_fixture()
    data["accounts"][0]["sizing"] = {"fraction": .1, "last_attempt": {
        "detail": {"sizing": {"amount": 3.21, "effective_cost": .517,
                                "used_fraction": .00321, "reason": "金额通过"}}}}
    data["accounts"][1]["sizing"] = {"fraction": .1, "last_attempt": {
        "detail": {"reason": "低于本市场最小份额"}}}
    html = fragment(data)
    assert "$3.21" in html and "0.32%" in html and "金额通过" in html
    assert "低于本市场最小份额" in html
    assert "40 / 60" in html and "10 / 30" in html


def test_sizing_cost_quote_cost_and_arrival_ceiling_are_distinct():
    data = snapshot_fixture()
    data["accounts"][0]["sizing"] = {"last_attempt": {"detail": {"sizing": {
        "amount": 5, "sizing_effective_cost": .5401, "effective_cost": .5172,
        "effective_cost_ceiling": .5483, "used_fraction": .005,
    }}}}
    html = fragment(data)
    assert "保守定仓成本 / 份</dt><dd>$0.5401" in html
    assert "当前全量报价含费成本 / 份</dt><dd>$0.5172" in html
    assert "到达成交含费成本上限 / 份</dt><dd>$0.5483" in html
    assert html.count("到达成交含费成本上限 / 份") == 1
    # Missing conservative sizing estimates remain missing, never inferred from quote.
    assert html.count("保守定仓成本 / 份</dt><dd>—") == 2


def test_all_displayed_strings_are_escaped():
    data = snapshot_fixture()
    evil = '<img src=x onerror="alert(1)">'
    data["state"] = evil
    data["latest_opportunity"]["probability"]["reason"] = evil
    data["latest_opportunity"]["signal"]["side"] = evil
    data["accounts"][0]["label"] = evil
    data["accounts"][0]["sizing"]["reason"] = evil
    data["errors"] = {evil: evil}
    data["comparison"]["note"] = evil
    html = fragment(data)
    assert evil not in html
    assert "&lt;img" in html
    assert "<script" not in html


def test_ready_label_does_not_claim_profitability_and_page_never_offers_writes():
    data = snapshot_fixture()
    data["latest_opportunity"]["probability"]["ready"] = True
    html = page(data)
    assert "概率已通过当前研究门槛" in html
    assert "通过不代表未来盈利" in html
    assert '<form' not in html and 'type="checkbox"' not in html
    assert "fetch('/fragment'" in html
    assert "setInterval(refresh, 5000)" in html
    assert "<meta http-equiv=\"refresh\"" not in html
    assert "prefers-reduced-motion" in html
    assert "保留上次快照，数据可能已过期" in html


@pytest.fixture
def live_test_server():
    reader = Mock(return_value=snapshot_fixture())
    server = serve(("127.0.0.1", 0), reader)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, reader
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def request(server, path="/", *, method="GET", headers=None):
    connection = http.client.HTTPConnection(*server.server_address, timeout=3)
    connection.request(method, path, headers=headers or {})
    response = connection.getresponse()
    result = response.status, response.read(), dict(response.getheaders())
    connection.close()
    return result


def test_server_serves_ssr_fragment_and_finite_json(live_test_server):
    server, reader = live_test_server
    for path in ("/", "/fragment", "/api/status"):
        status, body, headers = request(server, path)
        assert status == 200
        assert headers["Cache-Control"] == "no-store"
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
        assert headers["X-Content-Type-Options"] == "nosniff"
        if path == "/api/status":
            assert json.loads(body)["live_enabled"] is False
        else:
            assert "概率样本不足" in body.decode()
    status, body, _ = request(server, method="HEAD")
    assert status == 200 and body == b""


def test_health_distinguishes_live_process_from_unready_market(live_test_server):
    server, reader = live_test_server
    status, body, _ = request(server, "/health")
    assert status == 200
    data = json.loads(body)
    assert data["ok"] is True and data["feed_ready"] is False
    reader.return_value["state"] = "halted"
    assert json.loads(request(server, "/health")[1])["ok"] is True
    reader.return_value["state"] = "stopped"
    assert json.loads(request(server, "/health")[1])["ok"] is False


def test_invalid_numeric_state_returns_503_even_for_health_and_html(live_test_server):
    server, reader = live_test_server
    reader.return_value["accounts"][0]["cash_balance"] = float("nan")
    for path in ("/", "/fragment", "/api/status", "/health"):
        status, body, _ = request(server, path)
        assert status == 503 and b"NaN" not in body


def test_mutations_unknown_paths_and_cross_origin_are_rejected_without_callback(live_test_server):
    server, reader = live_test_server
    for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
        assert request(server, "/api/status", method=method)[0] == 405
    assert request(server, "/resume")[0] == 404
    for headers in ({"Host": "attacker.example"}, {"Host": "127.0.0.1@attacker.example"},
                    {"Host": "localhost/bad"}, {"Origin": "http://attacker.example"},
                    {"Origin": "null"}, {"Host": "localhost:notaport"}):
        assert request(server, "/api/status", headers=headers)[0] == 403
    reader.assert_not_called()
    host = f"127.0.0.1:{server.server_port}"
    assert request(server, "/api/status", headers={"Host": host, "Origin": "http://" + host})[0] == 200


def test_public_interface_bind_is_rejected():
    for host in ("0.0.0.0", "192.0.2.1", "example.com"):
        with pytest.raises(ValueError, match="loopback"):
            serve((host, 0), lambda: {})
