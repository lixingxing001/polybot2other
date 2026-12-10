from __future__ import annotations

import argparse
import gzip
import hashlib
import html
import hmac
from http.client import HTTPConnection, HTTPException
import ipaddress
import json
import mimetypes
import secrets
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from functools import lru_cache
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .bot import LiveOnceBlockedError, PaperTradingBot
from .config import Settings, load_settings
from .dashboard_transport import StatusStream, accepts_gzip, json_bytes
from .live_doctor import build_live_doctor_from_bot
from .forecast_comparison import forecast_comparison
from .forecast_forward import forecast_forward_status
from .forecast_observations import forecast_snapshot
from .paper_growth import PaperGrowthMonitor
from .exit_settle_paper import ExitSettlePaper, VARIANT_ID as EXIT_SETTLE_ID, is_exit_settle_scope
from .first_strong_rules import KEY as FIRST_STRONG_ID
from .strategy_league_report import StrategyLeagueReport
from .split_settings import MAX_LIMIT, MIN_LIMIT, parse_paper_limit, read_paper_limit, write_paper_limit
from .storage import PAPER_ORDER_STATUS_FILTERS, TradeStore


STATIC_DIR = Path(__file__).resolve().parent / "static"
COMPRESSIBLE_READ_ENDPOINTS = {
    "/api/kelly-r1", "/api/kelly-r1/view", "/api/kelly-r1/observer",
    "/api/status", "/api/exit-settle-paper", "/api/strategy-league", "/api/paper-growth", "/api/forecast-paper", "/api/forecast-comparison",
    "/api/strategy-experiments", "/api/orders", "/api/equity-curve", "/api/first-strong-paper",
}
STATUS_STREAM_INTERVAL_SECONDS = 1.0
STATUS_SNAPSHOT_CACHE_SECONDS = 0.5
LIVE_SNAPSHOT_CACHE_SECONDS = 0.5
POLYMARKET_STATUS_URL = "https://status.polymarket.com/v3/summary.json"
POLYMARKET_STATUS_PAGE_URL = "https://status.polymarket.com"
POLYMARKET_STATUS_CACHE_SECONDS = 30.0
POLYMARKET_STATUS_TIMEOUT_SECONDS = 3.0
POLYMARKET_STATUS_MAX_BYTES = 128 * 1024
POLYMARKET_STATUS_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "polybot2other-dashboard/0.1",
}


@lru_cache(maxsize=32)
def _static_representation(path: Path, mtime_ns: int, size: int, compressed: bool) -> tuple[bytes, str]:
    # File metadata is part of the cache key so a deployment replaces the cached bytes.
    data = path.read_bytes()
    etag = 'W/"' + hashlib.sha256(data).hexdigest() + '"'
    if compressed:
        data = gzip.compress(data, compresslevel=4, mtime=0)
    return data, etag


class DashboardServer(ThreadingHTTPServer):
    def __init__(self, server_address, handler_class, bot: PaperTradingBot) -> None:
        super().__init__(server_address, handler_class)
        self.bot = bot
        self.tsamam_paper_control_token = secrets.token_urlsafe(32)
        self.paper_growth = PaperGrowthMonitor(bot)
        self.strategy_league_report = StrategyLeagueReport(bot)
        self.exit_settle_paper = ExitSettlePaper(bot)
        self._status_snapshot_cache: dict[str, Any] | None = None
        self._status_snapshot_cache_at = 0.0
        self._status_snapshot_lock = threading.Lock()
        self._status_snapshot_refresh_lock = threading.Lock()
        self._live_snapshot_cache: dict[str, Any] | None = None
        self._live_snapshot_cache_at = 0.0
        self._live_snapshot_cache_key = ""
        self._live_snapshot_lock = threading.Lock()
        self._live_snapshot_refresh_lock = threading.Lock()
        self._polymarket_status_cache: dict[str, Any] | None = None
        self._polymarket_status_cache_at = 0.0
        self._polymarket_status_lock = threading.Lock()

    def status_snapshot(self) -> dict[str, Any]:
        now = time.time()
        with self._status_snapshot_lock:
            if (
                self._status_snapshot_cache is not None
                and now - self._status_snapshot_cache_at <= STATUS_SNAPSHOT_CACHE_SECONDS
            ):
                return self._status_snapshot_cache
            if self._status_snapshot_cache is not None:
                cached = self._status_snapshot_cache
                self._start_status_snapshot_refresh()
                return self.bot.refresh_status_runtime_overlay(cached)
            payload = self.bot.snapshot()
            self._status_snapshot_cache = payload
            self._status_snapshot_cache_at = time.time()
            return payload

    def _start_status_snapshot_refresh(self) -> bool:
        if not self._status_snapshot_refresh_lock.acquire(blocking=False):
            return False

        def _worker() -> None:
            try:
                payload = self.bot.snapshot()
                with self._status_snapshot_lock:
                    self._status_snapshot_cache = payload
                    self._status_snapshot_cache_at = time.time()
            finally:
                self._status_snapshot_refresh_lock.release()

        threading.Thread(target=_worker, name="polybot2other-status-cache-refresh", daemon=True).start()
        return True

    def live_snapshot(self, payload: dict[str, Any]) -> dict[str, Any]:
        btc_runtime_is_paused = getattr(self.bot, "btc_runtime_is_paused", None)
        if callable(btc_runtime_is_paused) and btc_runtime_is_paused():
            return self.bot.btc_runtime_paused_snapshot_response()
        market = payload.get("market") if isinstance(payload.get("market"), dict) else {}
        key = str(market.get("slug") or "")
        now = time.time()
        with self._live_snapshot_lock:
            if (
                self._live_snapshot_cache is not None
                and key
                and key == self._live_snapshot_cache_key
                and now - self._live_snapshot_cache_at <= LIVE_SNAPSHOT_CACHE_SECONDS
            ):
                cached = dict(self._live_snapshot_cache)
                cached["server_throttled_snapshot"] = True
                cached["updated_at"] = now
                return cached
            if self._live_snapshot_cache is not None:
                cached = dict(self._live_snapshot_cache)
                self._start_live_snapshot_refresh(payload, key)
                cached["server_refreshing_snapshot"] = True
                cached["updated_at"] = now
                return cached
        self._start_live_snapshot_refresh(payload, key)
        return {"ok": True, "accepted_snapshot": True, "updated_at": now}

    def _start_live_snapshot_refresh(self, payload: dict[str, Any], key: str) -> bool:
        if not self._live_snapshot_refresh_lock.acquire(blocking=False):
            return False
        payload_copy = dict(payload)

        def _worker() -> None:
            try:
                result = self.bot.ingest_live_snapshot(payload_copy)
                with self._live_snapshot_lock:
                    self._live_snapshot_cache = dict(result)
                    self._live_snapshot_cache_at = time.time()
                    self._live_snapshot_cache_key = key
            finally:
                self._live_snapshot_refresh_lock.release()

        threading.Thread(target=_worker, name="polybot2other-live-snapshot-refresh", daemon=True).start()
        return True

    def polymarket_status(self, force: bool = False) -> dict[str, Any]:
        now = time.time()
        with self._polymarket_status_lock:
            if (
                not force
                and self._polymarket_status_cache is not None
                and now - self._polymarket_status_cache_at <= POLYMARKET_STATUS_CACHE_SECONDS
            ):
                return _polymarket_status_response(self._polymarket_status_cache, cached=True, stale=False)
            try:
                payload = _fetch_polymarket_status_payload()
            except Exception as exc:  # noqa: BLE001 - 外部状态页失败时需要保留诊断信息
                message = str(exc) or exc.__class__.__name__
                sys.stderr.write(f"[polymarket-status] 官方状态刷新失败 error={message}\n")
                if self._polymarket_status_cache is not None:
                    fallback = _polymarket_status_response(self._polymarket_status_cache, cached=True, stale=True)
                    fallback["ok"] = False
                    fallback["error"] = message
                    return fallback
                return _polymarket_status_error_payload(message, checked_at=time.time())
            self._polymarket_status_cache = payload
            self._polymarket_status_cache_at = time.time()
            sys.stderr.write(
                "[polymarket-status] 官方状态刷新完成 "
                f"status={payload.get('summary_status')} incidents={payload.get('incident_count')}\n"
            )
            return _polymarket_status_response(payload, cached=False, stale=False)


class Handler(BaseHTTPRequestHandler):
    def _managed_live_runner(self, *, write: bool = False):
        if not ipaddress.ip_address(self.client_address[0]).is_loopback:
            raise PermissionError("实盘控制仅允许本机访问")
        host = self.headers.get("Host", "")
        parsed_host = urllib.parse.urlparse("http://" + host)
        if parsed_host.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise PermissionError("实盘控制请求来源无效")
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlparse(origin).netloc != host:
            raise PermissionError("请在本机交易页面操作实盘设置")
        runner = self.server.bot.managed_live
        if runner is None:
            raise ValueError("实盘模块尚未连接")
        if write:
            if self.headers.get_content_type() != "application/json":
                raise PermissionError("实盘设置须使用 JSON 请求")
            if not hmac.compare_digest(self.headers.get("X-Live-Control", ""), runner.control_token):
                raise PermissionError("页面连接已更新，请刷新后重试")
        return runner

    server: DashboardServer

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("%s - - [%s] %s\n" % (self.address_string(), self.log_date_time_string(), fmt % args))

    def _paper_reader(self, scope, variant_id):
        return self.server.exit_settle_paper if is_exit_settle_scope(scope, variant_id) else self.server.bot

    def _first_strong_snapshot(self, include_body=True):
        # The Paper runner owns its database. Only fetch its public, read-only account view.
        conn = HTTPConnection("127.0.0.1", 8793, timeout=2.5)
        try:
            conn.request("GET", "/api/status")
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError("Paper runner unavailable")
            payload = json.load(response)
            if not isinstance(payload, dict) or payload.get("key") != FIRST_STRONG_ID or payload.get("mode") != "paper":
                raise ValueError("unexpected Paper account")
        except (OSError, HTTPException, ValueError):
            self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, "首个强信号的独立模拟账本暂不可用", include_body)
            return
        finally:
            conn.close()
        self._send_json(payload, include_body)

    def _tsamam_live_preview(self, include_body=True, *, write=False, add=False):
        from .copy_market import WALLET

        try:
            runner = self._managed_live_runner(write=write)
        except PermissionError as exc:
            return self._send_error_json(HTTPStatus.FORBIDDEN, str(exc), include_body)
        except ValueError as exc:
            return self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, str(exc), include_body)
        accounts = runner.copy_live
        if accounts is None:
            return self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, "跟单实盘服务尚未连接", include_body)
        try:
            if write:
                command = self._read_json_body()
                if add:
                    if set(command) != {"account"}:
                        raise ValueError("请输入要添加的跟单账户")
                    member = accounts.add(command["account"])
                    return self._send_json({"leader": member.wallet, "leader_name": member.name})
                if (set(command) - {"leader"} != {"enabled", "revision"} or type(command["enabled"]) is not bool
                        or type(command["revision"]) is not int or command["revision"] < 0):
                    raise ValueError("跟单开关参数无效")
                member = accounts.member(command.get("leader", WALLET))
            else:
                params = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, keep_blank_values=True)
                leaders = params.get("leader", [WALLET])
                if len(leaders) != 1:
                    raise ValueError("请选择一个跟单账户")
                member = accounts.member(leaders[0])
        except (ValueError, UnicodeError) as exc:
            return self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc), include_body)
        except RuntimeError as exc:
            return self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, str(exc), include_body)
        if write:
            try:
                member.worker.set_enabled(command["enabled"], expected_revision=command["revision"])
            except (ValueError, RuntimeError) as exc:
                return self._send_error_json(HTTPStatus.CONFLICT, str(exc))
        self._send_json(accounts.view(member, quotes=include_body), include_body)

    def _tsamam_manual_sell(self, *, confirm):
        from .copy_market import WALLET

        try:
            runner = self._managed_live_runner(write=True)
        except PermissionError as exc:
            return self._send_error_json(HTTPStatus.FORBIDDEN, str(exc))
        except ValueError as exc:
            return self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, str(exc))
        accounts = runner.copy_live
        if accounts is None:
            return self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, "跟单实盘服务尚未连接")
        field = "quote_id" if confirm else "token"
        try:
            body = self._read_json_body()
            value = body.get(field)
            if (set(body) - {"leader"} != {field} or not isinstance(value, str) or not value.isascii()
                    or not 0 < len(value) <= 128 or value.strip() != value
                    or (not confirm and (not value.isdecimal() or int(value) >= 2**256))):
                raise ValueError
            member = accounts.member(body.get("leader", WALLET))
        except (ValueError, UnicodeError):
            return self._send_error_json(HTTPStatus.BAD_REQUEST, "卖出账户或请求参数无效")
        try:
            worker = member.worker
            result = worker.manual_sell_confirm(value) if confirm else worker.manual_sell_preview(value)
        except ValueError as exc:
            return self._send_error_json(HTTPStatus.CONFLICT, str(exc))
        except Exception:
            message = "卖出状态暂时无法核实，请查看实盘委托记录" if confirm else "暂时无法取得卖出报价，请稍后重试"
            return self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, message)
        self._send_json({**result, "leader": member.wallet, "leader_name": member.name})

    def _local_paper_control(self):
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        try:
            addr = urllib.parse.urlsplit("http://" + host)
            return (ipaddress.ip_address(self.client_address[0]).is_loopback
                    and addr.hostname in {"127.0.0.1", "localhost", "::1"}
                    and not (addr.username or addr.password or addr.path or addr.query or addr.fragment)
                    and (origin is None or origin in {"http://" + host, "https://" + host})
                    and self.headers.get("Sec-Fetch-Site") not in {"same-site", "cross-site"})
        except ValueError:
            return False

    def _tsamam_paper_sell(self, confirm=False, *, settings=False, add=False):
        from .copy_market import WALLET, address
        from .copy_paper_settings import PaperSettingsChange

        provided = self.headers.get("X-Paper-Control", "")
        expected = self.server.tsamam_paper_control_token
        if (not self._local_paper_control() or self.headers.get_content_type() != "application/json"
                or not provided.isascii() or not hmac.compare_digest(provided, expected)):
            return self._send_error_json(HTTPStatus.FORBIDDEN, "请从本机跟单页操作模拟持仓")
        field = "quote_id" if confirm else "token"
        try:
            payload = self._read_json_body()
            if add:
                from .copy_accounts import register_source
                if set(payload) != {"account"}:
                    raise ValueError
                wallet, name = register_source(payload["account"])
                runner = self.server.bot.managed_live
                if runner is not None and runner.copy_live is not None:
                    runner.copy_live.remember(wallet, name)
                return self._send_json({"leader": wallet, "leader_name": name})
            wallet = address(payload.get("leader", WALLET))
            if settings:
                change = PaperSettingsChange.parse(payload)
                path = "/api/settings"
            else:
                value = payload.get(field)
                if (set(payload) - {"leader"} != {field} or not isinstance(value, str) or not value.isascii()
                        or (confirm and (len(value) != 32 or any(c not in "0123456789abcdef" for c in value)))
                        or (not confirm and (not 1 <= len(value) <= 78 or not value.isdecimal() or int(value) >= 2**256))):
                    raise ValueError
                path = "/api/manual-sell/confirm" if confirm else "/api/manual-sell/preview"
        except (UnicodeError, ValueError) as exc:
            return self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc) or "模拟账户或请求参数无效")
        except RuntimeError as exc:
            return self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, str(exc))
        port = self._public_paper_routes["/api/tsamam-copy"][1]
        conn = HTTPConnection("127.0.0.1", port, timeout=12)
        try:
            conn.request("POST", path, body=json_bytes(payload), headers={
                "Content-Type": "application/json", "X-Paper-Action": "follow-account" if settings else "manual-sell",
            })
            response = conn.getresponse()
            raw = response.read(16385)
            if len(raw) > 16384:
                raise ValueError
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError
            if response.status in {400, 403, 404, 409, 503} and isinstance(result.get("error"), str):
                return self._send_error_json(HTTPStatus(response.status), result["error"])
            if (response.status != 200 or result.get("mode") != "PAPER_ONLY"
                    or result.get("leader", WALLET) != wallet):
                raise ValueError
            if settings and change.principal is not None and (
                result.get("leader") != change.leader or result.get("principal") != change.principal
                or type(result.get("paper_revision")) is not int
            ):
                raise ValueError
        except (OSError, HTTPException, ValueError):
            message = "模拟设置待核实，请刷新查看" if settings else (
                "模拟卖出结果暂未核实，请查看模拟成交记录" if confirm else "模拟报价暂不可用")
            return self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, message)
        finally:
            conn.close()
        self._send_json(result)

    def _public_paper_snapshot(self, include_body=True):
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path
        expected, port, path = self._public_paper_routes[route]
        if route == "/api/tsamam-copy":
            from .copy_market import WALLET, address
            try:
                ids = urllib.parse.parse_qs(parsed.query, keep_blank_values=True).get("leader", [WALLET])
                if len(ids) != 1:
                    raise ValueError("请选择一个跟单账户")
                wallet = address(ids[0])
                if wallet != WALLET:
                    path += "?" + urllib.parse.urlencode({"leader": wallet})
            except ValueError as exc:
                return self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc), include_body)
        conn = HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError("runner unavailable")
            if route == "/api/kelly-r1/view":
                # The isolated runner owns the presentation of its frozen experiment.
                # Deliver inert markup as JSON. The tab accepts only display elements.
                if response.headers.get_content_type() != "text/html":
                    raise ValueError("unexpected Kelly view")
                limit = 2 * 1024 * 1024
                body = response.read(limit + 1)
                if not body or len(body) > limit:
                    raise ValueError("invalid Kelly view")
                data = {"html": body.decode("utf-8")}
            else:
                data = json.load(response)
                key = "strategy_id" if route == "/api/kelly-r1" else "strategy"
                if route == "/api/tsamam-copy" and data.get("wallet", WALLET) != wallet:
                    raise ValueError("unexpected source wallet")
                if data.get(key) != expected or data.get("mode") != "PAPER_ONLY":
                    raise ValueError("unexpected Paper account")
        except (OSError, HTTPException, ValueError, AttributeError):
            label = "跟单" if route == "/api/tsamam-copy" else "凯利"
            self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, label + "模拟服务暂不可用", include_body)
            return
        finally:
            conn.close()
        if route == "/api/tsamam-copy" and self._local_paper_control():
            data["paper_control_token"] = self.server.tsamam_paper_control_token
        self._send_json(data, include_body)

    _paper_limit_folders = {
        "/api/kelly-r1/settings": "kelly-observer-public",
    }

    def _paper_limit(self, route, *, write=False, include_body=True):
        path = Path(self.server.bot.settings.db_path).parent / self._paper_limit_folders[route] / "settings.json"
        if write:
            host = self.headers.get("Host", "")
            origin = self.headers.get("Origin")
            if (self.headers.get_content_type() != "application/json"
                    or self.headers.get("X-EdgePulse-Control") != "paper-limit"
                    or not ipaddress.ip_address(self.client_address[0]).is_loopback
                    or urllib.parse.urlsplit("http://" + host).hostname not in {"127.0.0.1", "localhost", "::1"}
                    or (origin and origin not in {"http://" + host, "https://" + host})):
                return self._send_error_json(HTTPStatus.FORBIDDEN, "请在本机面板保存模拟额度", include_body)
            try:
                value = parse_paper_limit(self._read_json_body().get("limit_usd"))
            except ValueError as exc:
                return self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc), include_body)
        try:
            if write:
                write_paper_limit(path, value)
            else:
                value = read_paper_limit(path)
        except (OSError, ValueError):
            return self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, "暂时无法读写该模拟策略的额度配置", include_body)
        self._send_json({"limit_usd": float(value), "min_usd": float(MIN_LIMIT), "max_usd": float(MAX_LIMIT)}, include_body)

    def _kelly_observer_snapshot(self, include_body=True):
        path = Path(self.server.bot.settings.db_path).parent / "kelly-observer-public" / "status.json"
        try:
            with path.open("rb") as stream:
                body = stream.read(131073)
            if len(body) > 131072:
                raise ValueError("oversized observer snapshot")
            data = json.loads(body)
            if (data["strategy_id"] != "KELLY_RAW_FIXED_5_PAPER_V1" or data["mode"] != "PAPER_ONLY"
                    or not isinstance(data["summary"], dict) or not isinstance(data["recent"], list)):
                raise ValueError("invalid observer snapshot")
            age = time.time() - data["as_of"]
            data["stale"] = not 0 <= age <= 15
        except (OSError, TypeError, ValueError, KeyError):
            return self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, "暂时读不到信号观察组", include_body)
        self._send_json(data, include_body)

    _public_paper_routes = {
        "/api/kelly-r1": ("KELLY_R1_PAPER_V1", 8799, "/api/status"),
        "/api/kelly-r1/view": ("KELLY_R1_PAPER_V1", 8799, "/fragment"),
        "/api/tsamam-copy": ("TSAMAM_COPY_PAPER_V1", 8798, "/api/status"),
    }

    def do_HEAD(self) -> None:  # noqa: N802 - stdlib handler API
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/api/tsamam-copy/live":
            return self._tsamam_live_preview(include_body=False)
        query = urllib.parse.parse_qs(parsed.query)
        if path in self._public_paper_routes:
            return self._public_paper_snapshot(include_body=False)
        if path == "/api/kelly-r1/observer":
            return self._kelly_observer_snapshot(include_body=False)
        if path in self._paper_limit_folders:
            return self._paper_limit(path, include_body=False)
        if path == "/api/first-strong-paper":
            return self._first_strong_snapshot(include_body=False)
        if path == "/strategy-review.html":
            self._send_static("strategy-review.html", include_body=False)
            return
        if path == "/":
            self._send_static("index.html", include_body=False)
            return
        if path == "/api/status":
            self._send_json(self.server.status_snapshot(), include_body=False)
            return
        if path == "/api/forecast-paper":
            strategy_id = _query_str_optional(query, "strategy_id") or "FORECAST_PAPER"
            self._send_json(forecast_snapshot(self.server.bot, strategy_id), include_body=False)
            return
        if path == "/api/forecast-comparison":
            self._send_json(forecast_comparison(self.server.bot), include_body=False)
            return
        if path == "/api/forecast-forward":
            self._send_json(forecast_forward_status(self.server.bot), include_body=False)
            return
        if path == "/api/exit-settle-paper":
            self._send_json(self.server.exit_settle_paper.snapshot(), include_body=False)
            return
        if path == "/api/strategy-league":
            self._send_json(self.server.strategy_league_report.snapshot(), include_body=False)
            return
        if path == "/api/paper-growth":
            self._send_json(self.server.paper_growth.snapshot(), include_body=False)
            return
        if path == "/api/polymarket-status":
            self._send_json(self.server.polymarket_status(force=False), include_body=False)
            return
        if path == "/api/btc-runtime":
            self._send_json({"btc_runtime": self.server.bot.btc_runtime()}, include_body=False)
            return
        if path == "/api/market-llm-terminal":
            self._send_json(self.server.bot.market_llm_terminal(), include_body=False)
            return
        if path == "/api/market-scout-state":
            self._send_json(self.server.bot.market_scout_state(), include_body=False)
            return
        if path == "/api/market-scout-settings":
            self._send_json(self.server.bot.market_scout_settings(), include_body=False)
            return
        if path == "/api/actor-analysis":
            self._send_json(self.server.bot.actor_analysis(force=False), include_body=False)
            return
        if path == "/api/llm-review":
            self._send_json(self.server.bot.llm_decision_review(), include_body=False)
            return
        if path == "/api/equity-curve":
            self._send_json(self.server.bot.equity_curve_window(), include_body=False)
            return
        if path == "/api/orders":
            self._send_json(self.server.bot.orders_page(), include_body=False)
            return
        if path == "/api/live-settings":
            self._send_json(self.server.bot.live_settings(), include_body=False)
            return
        if path == "/api/live-preflight":
            self._send_json(self.server.bot.live_preflight(), include_body=False)
            return
        if path == "/api/live-open-orders":
            self._send_json(self.server.bot.live_open_orders(force=False), include_body=False)
            return
        if path == "/api/live-evidence":
            self._send_json(self.server.bot.live_evidence(force=False), include_body=False)
            return
        if path == "/api/live-doctor":
            payload = build_live_doctor_from_bot(self.server.bot, refresh=False)
            self._send_json({"live_doctor": payload.get("live_doctor")}, include_body=False)
            return
        if path == "/api/strategy-experiments":
            self._send_json(self.server.bot.strategy_experiments_snapshot(), include_body=False)
            return
        if path == "/api/strategy-experiments-retrospective":
            self._send_json(self.server.bot.strategy_experiments_retrospective(), include_body=False)
            return
        if path == "/api/strategy-experiments-tables":
            self._send_json(self.server.bot.strategy_experiments_tables(), include_body=False)
            return
        if path == "/api/aggressive-edge-sample-candidates":
            self._send_json(self.server.bot.aggressive_edge_sample_candidates(), include_body=False)
            return
        if path == "/strategy-experiments-retrospective.html":
            self._send_html(
                _strategy_experiments_retrospective_report_html(
                    self.server.bot.strategy_experiments_retrospective(),
                    generated_at=time.time(),
                ),
                include_body=False,
            )
            return
        if path.startswith("/static/"):
            self._send_static(path.removeprefix("/static/"), include_body=False)
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/api/tsamam-copy/live":
            return self._tsamam_live_preview()
        query = urllib.parse.parse_qs(parsed.query)
        if path in self._public_paper_routes:
            return self._public_paper_snapshot()
        if path == "/api/kelly-r1/observer":
            return self._kelly_observer_snapshot()
        if path in self._paper_limit_folders:
            return self._paper_limit(path)
        if path == "/api/first-strong-paper":
            return self._first_strong_snapshot()
        if path == "/api/managed-live":
            try:
                runner = self._managed_live_runner()
                self._send_json({**runner.snapshot(), "control_token": runner.control_token})
            except PermissionError as exc:
                self._send_error_json(HTTPStatus.FORBIDDEN, str(exc))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/strategy-review.html":
            self._send_static("strategy-review.html")
            return
        if path == "/":
            self._send_static("index.html")
            return
        if path == "/api/status":
            self._send_json(self.server.status_snapshot())
            return
        if path == "/api/forecast-paper":
            strategy_id = _query_str_optional(query, "strategy_id") or "FORECAST_PAPER"
            self._send_json(forecast_snapshot(self.server.bot, strategy_id))
            return
        if path == "/api/forecast-comparison":
            self._send_json(forecast_comparison(self.server.bot))
            return
        if path == "/api/forecast-forward":
            self._send_json(forecast_forward_status(self.server.bot))
            return
        if path == "/api/exit-settle-paper":
            self._send_json(self.server.exit_settle_paper.snapshot())
            return
        if path == "/api/strategy-league":
            self._send_json(self.server.strategy_league_report.snapshot())
            return
        if path == "/api/paper-growth":
            self._send_json(self.server.paper_growth.snapshot())
            return
        if path == "/api/polymarket-status":
            try:
                refresh = _query_bool_optional(query, "refresh", False)
                self._send_json(self.server.polymarket_status(force=refresh))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/api/btc-runtime":
            self._send_json({"btc_runtime": self.server.bot.btc_runtime()})
            return
        if path == "/api/market-llm-terminal":
            try:
                limit = _query_int(query, "limit", 80, 1, 200)
                after_seq = _query_int(query, "after_seq", 0, 0, 1_000_000_000)
                self._send_json(self.server.bot.market_llm_terminal(limit=limit, after_seq=after_seq))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/api/market-scout-state":
            try:
                order_limit = _query_int(query, "order_limit", 30, 1, 100)
                order_offset = _query_int(query, "order_offset", 0, 0, 100_000)
                quote_refresh = _query_bool_optional(query, "quote_refresh", False)
                self._send_json(
                    self.server.bot.market_scout_state(
                        order_limit=order_limit,
                        order_offset=order_offset,
                        quote_refresh=quote_refresh,
                    )
                )
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/api/market-scout-settings":
            self._send_json(self.server.bot.market_scout_settings())
            return
        if path == "/api/status-stream":
            self._send_status_stream(delta=query.get("format") == ["delta"])
            return
        if path == "/api/actor-analysis":
            try:
                refresh = _query_bool_optional(query, "refresh", False)
                self._send_json(self.server.bot.actor_analysis(force=refresh))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/api/llm-review":
            try:
                limit = _query_int(query, "limit", 80, 1, 300)
                self._send_json(self.server.bot.llm_decision_review(limit))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/api/recent-trades":
            try:
                limit = _query_int(query, "limit", 100, 1, 500)
                offset = _query_int(query, "offset", 0, 0, 100_000)
                start_at = _query_float_optional(query, "start_at", 0, 4_102_444_800)
                end_at = _query_float_optional(query, "end_at", 0, 4_102_444_800)
                account_scope = _query_str_optional(query, "account_scope") or "main"
                variant_id = _query_str_optional(query, "variant_id") or _query_str_optional(query, "variant")
                self._send_json(
                    self._paper_reader(account_scope, variant_id).recent_trades_page(
                        limit,
                        offset,
                        start_at,
                        end_at,
                        account_scope=account_scope,
                        variant_id=variant_id,
                    )
                )
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/api/orders":
            try:
                limit = _query_int(query, "limit", 20, 1, 200)
                offset = _query_int(query, "offset", 0, 0, 100_000)
                status_filter = _query_choice(query, "status", set(PAPER_ORDER_STATUS_FILTERS), "all")
                account_scope = _query_str_optional(query, "account_scope") or "main"
                variant_id = _query_str_optional(query, "variant_id") or _query_str_optional(query, "variant")
                self._send_json(
                    self._paper_reader(account_scope, variant_id).orders_page(
                        limit,
                        offset,
                        status_filter,
                        account_scope=account_scope,
                        variant_id=variant_id,
                    )
                )
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/api/order-fills":
            try:
                order_id = _query_int(query, "order_id", 0, 1, 1_000_000_000)
                account_scope = _query_str_optional(query, "account_scope") or "main"
                variant_id = _query_str_optional(query, "variant_id") or _query_str_optional(query, "variant")
                self._send_json(self._paper_reader(account_scope, variant_id).order_fills(order_id, account_scope=account_scope, variant_id=variant_id))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/api/equity-curve":
            try:
                days = _query_int(query, "days", 90, 1, 365)
                max_points = _query_int(query, "max_points", 1200, 2, 5000)
                account_scope = _query_str_optional(query, "account_scope") or "main"
                variant_id = _query_str_optional(query, "variant_id") or _query_str_optional(query, "variant")
                if is_exit_settle_scope(account_scope, variant_id):
                    self._send_json(self.server.exit_settle_paper.equity_curve_window(
                        days, max_points, full_history=_query_bool_optional(query, "full_history", False)))
                    return
                self._send_json(
                    self.server.bot.equity_curve_window(
                        days,
                        max_points,
                        account_scope=account_scope,
                        variant_id=variant_id,
                    )
                )
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/api/strategy-experiments":
            try:
                variant_id = _query_str_optional(query, "variant_id") or _query_str_optional(query, "variant")
                if variant_id:
                    trade_limit = _query_int(query, "trade_limit", 50, 1, 200)
                    order_limit = _query_int(query, "order_limit", 50, 1, 200)
                    if variant_id == EXIT_SETTLE_ID:
                        self._send_json(self.server.exit_settle_paper.snapshot(trade_limit, order_limit))
                    else:
                        self._send_json(self.server.bot.strategy_experiment_detail(variant_id, trade_limit, order_limit))
                else:
                    self._send_json(self.server.bot.strategy_experiments_snapshot())
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/api/strategy-experiments-retrospective":
            try:
                start_at = _query_float_optional(query, "start_at", 0, 4_102_444_800)
                end_at = _query_float_optional(query, "end_at", 0, 4_102_444_800)
                self._send_json(self.server.bot.strategy_experiments_retrospective(start_at, end_at))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/api/strategy-experiments-tables":
            try:
                trade_limit = _query_int(query, "trade_limit", 100, 1, 500)
                order_limit = _query_int(query, "order_limit", 20, 1, 200)
                status_filter = _query_choice(query, "status", set(PAPER_ORDER_STATUS_FILTERS), "all")
                start_at = _query_float_optional(query, "start_at", 0, 4_102_444_800)
                end_at = _query_float_optional(query, "end_at", 0, 4_102_444_800)
                self._send_json(
                    self.server.bot.strategy_experiments_tables(
                        trade_limit=trade_limit,
                        order_limit=order_limit,
                        order_status_filter=status_filter,
                        start_at=start_at,
                        end_at=end_at,
                    )
                )
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/api/aggressive-edge-sample-candidates":
            try:
                version = _query_str_optional(query, "version") or "V12"
                limit = _query_int(query, "limit", 8, 1, 100)
                offset = _query_int(query, "offset", 0, 0, 100_000)
                self._send_json(self.server.bot.aggressive_edge_sample_candidates(version, limit, offset))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/strategy-experiments-retrospective.html":
            try:
                start_at = _query_float_optional(query, "start_at", 0, 4_102_444_800)
                end_at = _query_float_optional(query, "end_at", 0, 4_102_444_800)
                report = self.server.bot.strategy_experiments_retrospective(start_at, end_at)
                self._send_html(_strategy_experiments_retrospective_report_html(report, generated_at=time.time()))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/api/live-settings":
            self._send_json(self.server.bot.live_settings())
            return
        if path == "/api/live-health":
            self._send_json(self.server.bot.live_health())
            return
        if path == "/api/live-preflight":
            try:
                include_snapshot = _query_bool_optional(query, "include_snapshot", True)
                payload = self.server.bot.live_preflight()
                if not include_snapshot:
                    payload = {"live_preflight": payload.get("live_preflight")}
                self._send_json(payload)
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/api/live-open-orders":
            self._send_json(self.server.bot.live_open_orders(force=True))
            return
        if path == "/api/live-evidence":
            try:
                external_order_id = _query_str_optional(query, "external_order_id")
                force = _query_bool_optional(query, "force", True)
                include_snapshot = _query_bool_optional(query, "include_snapshot", False)
                payload = self.server.bot.live_evidence(external_order_id, force=force)
                if not include_snapshot:
                    payload = {"live_evidence": payload.get("live_evidence")}
                self._send_json(payload)
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/api/live-doctor":
            try:
                refresh = _query_bool_optional(query, "refresh", True)
                include_snapshot = _query_bool_optional(query, "include_snapshot", False)
                payload = build_live_doctor_from_bot(self.server.bot, refresh=refresh)
                if not include_snapshot:
                    payload = {"live_doctor": payload.get("live_doctor")}
                self._send_json(payload)
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == "/api/current-market":
            self.server.bot.tick()
            self._send_json(self.server.bot.snapshot())
            return
        if path.startswith("/static/"):
            self._send_static(path.removeprefix("/static/"))
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        if self.path == "/api/tsamam-copy/paper/accounts":
            return self._tsamam_paper_sell(add=True)
        if self.path == "/api/tsamam-copy/paper/settings":
            return self._tsamam_paper_sell(settings=True)
        if self.path == "/api/tsamam-copy/paper/sell/preview":
            return self._tsamam_paper_sell(False)
        if self.path == "/api/tsamam-copy/paper/sell/confirm":
            return self._tsamam_paper_sell(True)
        if self.path == "/api/tsamam-copy/live/sell/preview":
            return self._tsamam_manual_sell(confirm=False)
        if self.path == "/api/tsamam-copy/live/sell/confirm":
            return self._tsamam_manual_sell(confirm=True)
        if self.path == "/api/tsamam-copy/live/accounts":
            return self._tsamam_live_preview(write=True, add=True)
        if self.path == "/api/tsamam-copy/live/settings":
            return self._tsamam_live_preview(write=True)
        if self.path in self._paper_limit_folders:
            return self._paper_limit(self.path, write=True)
        if self.path == "/api/tick":
            self.server.bot.tick()
            self._send_json(self.server.bot.snapshot())
            return
        if self.path == "/api/live-snapshot":
            try:
                payload = self._read_json_body()
                self._send_json(self.server.live_snapshot(payload))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            except (RuntimeError, urllib.error.URLError, TimeoutError) as exc:
                self._send_error_json(HTTPStatus.CONFLICT, str(exc))
            return
        if self.path == "/api/strategy-settings":
            try:
                payload = self._read_json_body()
                enabled = _read_bool(payload, "pair_strategy_enabled")
                self._send_json(self.server.bot.set_pair_strategy_enabled(enabled))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if self.path == "/api/paper-pause":
            try:
                payload = self._read_json_body()
                paused = _read_bool(payload, "paused")
                self._send_json(self.server.bot.set_paper_trading_paused(paused))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if self.path == "/api/managed-live/settings":
            try:
                runner = self._managed_live_runner(write=True)
                self._send_json(runner.update_settings(self._read_json_body()))
            except PermissionError as exc:
                self._send_error_json(HTTPStatus.FORBIDDEN, str(exc))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if self.path == "/api/managed-live/reset-loss-limit":
            try:
                runner = self._managed_live_runner(write=True)
                payload = self._read_json_body()
                if not isinstance(payload, dict) or set(payload) != {"strategy_id"}:
                    raise ValueError("请指定需要重置亏损限额的实盘策略")
                self._send_json(runner.reset_loss_limit(payload["strategy_id"]))
            except PermissionError as exc:
                self._send_error_json(HTTPStatus.FORBIDDEN, str(exc))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if self.path == "/api/managed-live/sell":
            try:
                runner = self._managed_live_runner(write=True)
                payload = self._read_json_body()
                self._send_json(runner.close_position(str(payload.get("strategy_id", "")), int(payload.get("position_id", 0))))
            except PermissionError as exc:
                self._send_error_json(HTTPStatus.FORBIDDEN, str(exc))
            except (ValueError, TypeError) as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            except Exception as exc:
                self._send_error_json(HTTPStatus.CONFLICT, f"卖出暂未完成（{type(exc).__name__}），请查看订单确认状态")
            return
        if self.path == "/api/btc-runtime":
            try:
                payload = self._read_json_body()
                paused = _read_bool(payload, "paused")
                self._send_json(self.server.bot.set_btc_runtime_paused(paused))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if self.path == "/api/market-scout-settings":
            try:
                payload = self._read_json_body()
                self._send_json(self.server.bot.update_market_scout_settings(payload))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if self.path == "/api/live-settings":
            try:
                payload = self._read_json_body()
                self._send_json(self.server.bot.update_live_settings(payload))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if self.path == "/api/live-reload-credentials":
            try:
                self._send_json(self.server.bot.reload_live_credentials())
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if self.path == "/api/live-toggle":
            try:
                payload = self._read_json_body()
                enabled = _read_bool(payload, "enabled")
                self._send_json(self.server.bot.set_live_enabled(enabled))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if self.path == "/api/live-preflight":
            try:
                self._send_json(self.server.bot.live_preflight())
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if self.path == "/api/live-once":
            try:
                payload = self._read_json_body()
                self._send_json(
                    self.server.bot.run_live_once(
                        confirm=str(payload.get("confirm") or ""),
                        max_stake_dollars=_body_float(payload, "max_stake_dollars", 0.01, 1_000_000.0),
                        acknowledge_compliance=_body_bool_optional(payload, "acknowledge_compliance", False),
                        disable_after=_body_bool_optional(payload, "disable_after", True),
                        refresh=_body_bool_optional(payload, "refresh", True),
                        reconcile_wait_seconds=_body_float_optional(
                            payload,
                            "reconcile_wait_seconds",
                            0.0,
                            120.0,
                            0.0,
                        ),
                        reconcile_poll_seconds=_body_float_optional(
                            payload,
                            "reconcile_poll_seconds",
                            0.1,
                            10.0,
                            1.0,
                        ),
                        wait_ready_seconds=_body_float_optional(
                            payload,
                            "wait_ready_seconds",
                            0.0,
                            1800.0,
                            0.0,
                        ),
                        ready_poll_seconds=_body_float_optional(
                            payload,
                            "ready_poll_seconds",
                            0.25,
                            30.0,
                            2.0,
                        ),
                        include_evidence=_body_bool_optional(payload, "include_evidence", True),
                    )
                )
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            except LiveOnceBlockedError as exc:
                self._send_json_status(HTTPStatus.CONFLICT, exc.payload)
            except RuntimeError as exc:
                self._send_error_json(HTTPStatus.CONFLICT, str(exc))
            return
        if self.path == "/api/live-emergency-stop":
            try:
                self._send_json(self.server.bot.live_emergency_stop())
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if self.path == "/api/live-sell":
            try:
                payload = self._read_json_body()
                trade_id = _body_int(payload, "trade_id", 1, 1_000_000_000)
                self._send_json(self.server.bot.sell_live_trade(trade_id))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            except RuntimeError as exc:
                self._send_error_json(HTTPStatus.CONFLICT, str(exc))
            return
        if self.path == "/api/cancel-order":
            try:
                payload = self._read_json_body()
                order_id = _body_int(payload, "order_id", 1, 1_000_000_000)
                self._send_json(self.server.bot.cancel_order(order_id))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if self.path == "/api/cancel-orders":
            try:
                payload = self._read_json_body()
                scope = _body_choice(payload, "scope", {"current_market", "all"}, "current_market")
                self._send_json(self.server.bot.cancel_orders(scope))
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        if length > 128 * 1024:
            raise ValueError("request body too large")
        data = self.rfile.read(length)
        payload = json.loads(data.decode("utf-8"))
        return payload if isinstance(payload, dict) else {}

    def _send_json(self, payload: dict[str, Any], include_body: bool = True) -> None:
        data = json_bytes(payload)
        path = urllib.parse.urlsplit(self.path).path
        compressible = (
            self.command in {"GET", "HEAD"}
            and path in COMPRESSIBLE_READ_ENDPOINTS
            and b'"control_token":' not in data
        )
        compressed = compressible and len(data) >= 512 and accepts_gzip(self.headers.get("Accept-Encoding", ""))
        if compressed:
            data = gzip.compress(data, compresslevel=4, mtime=0)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if compressible:
            self.send_header("Vary", "Accept-Encoding")
        if compressed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if include_body:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                return

    def _send_status_stream(self, *, delta: bool = False) -> None:
        current = json_bytes(self.server.status_snapshot())
        compress = accepts_gzip(self.headers.get("Accept-Encoding", "")) and b'"control_token":' not in current
        encoder = zlib.compressobj(level=4, wbits=16 + zlib.MAX_WBITS) if compress else None
        stream = StatusStream() if delta else None
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Vary", "Accept-Encoding")
        if compress:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        first = True
        try:
            while True:
                if encoder and b'"control_token":' in current:
                    # Reconnect and renegotiate before sending a sensitive snapshot.
                    self.close_connection = True
                    return
                frame = stream.frame(current) if stream else b"data: " + current + b"\n\n"
                if stream and first:
                    frame = b"retry: 2000\n" + frame
                if encoder:
                    frame = encoder.compress(frame) + encoder.flush(zlib.Z_SYNC_FLUSH)
                self.wfile.write(frame)
                self.wfile.flush()
                first = False
                time.sleep(STATUS_STREAM_INTERVAL_SECONDS)
                current = json_bytes(self.server.status_snapshot())
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return

    def _send_json_status(self, status: HTTPStatus, payload: dict[str, Any], include_body: bool = True) -> None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if include_body:
            try:
                self.wfile.write(data)
            except BrokenPipeError:
                return

    def _send_error_json(self, status: HTTPStatus, message: str, include_body: bool = True) -> None:
        payload = {"error": message}
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if include_body:
            try:
                self.wfile.write(data)
            except BrokenPipeError:
                return

    def _send_html(self, payload: str, include_body: bool = True) -> None:
        data = payload.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if include_body:
            try:
                self.wfile.write(data)
            except BrokenPipeError:
                return

    def _send_static(self, relative: str, include_body: bool = True) -> None:
        path = (STATIC_DIR / relative).resolve()
        if not str(path).startswith(str(STATIC_DIR.resolve())) or not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
            return
        stat = path.stat()
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if path.suffix == ".js":
            content_type = "application/javascript; charset=utf-8"
        elif path.suffix in {".html", ".css"}:
            content_type = f"{content_type}; charset=utf-8"
        compressible = path.suffix in {".js", ".css", ".html", ".svg", ".json"} and stat.st_size >= 512
        compressed = compressible and accepts_gzip(self.headers.get("Accept-Encoding", ""))
        data, etag = _static_representation(path, stat.st_mtime_ns, stat.st_size, compressed)
        cacheable = path.suffix != ".html"
        validators = {v.strip().removeprefix("W/") for v in self.headers.get("If-None-Match", "").split(",")}
        unchanged = cacheable and ("*" in validators or etag.removeprefix("W/") in validators)
        self.send_response(HTTPStatus.NOT_MODIFIED if unchanged else HTTPStatus.OK)
        self.send_header("Cache-Control", "private, no-cache" if cacheable else "no-store")
        if cacheable:
            self.send_header("ETag", etag)
        if compressible:
            self.send_header("Vary", "Accept-Encoding")
        if not unchanged:
            self.send_header("Content-Type", content_type)
            if compressed:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if include_body and not unchanged:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                return


def _strategy_experiments_retrospective_report_html(report: dict[str, Any], generated_at: float | None = None) -> str:
    generated_at = time.time() if generated_at is None else float(generated_at)
    profit = report.get("profit_summary") or {}
    decision = report.get("decision_summary") or {}
    window = report.get("window") or {}
    variants = report.get("variants") if isinstance(report.get("variants"), list) else []
    title = "策略实验复盘报告"
    rows = "\n".join(_strategy_report_row(row, index + 1) for index, row in enumerate(variants))
    if not rows:
        rows = '<tr><td colspan="17" class="empty">暂无策略实验数据</td></tr>'
    missing_rows = "\n".join(_strategy_report_pending_row(row) for row in decision.get("missing_sample_variants") or [])
    if not missing_rows:
        missing_rows = '<tr><td colspan="5" class="empty">暂无待补样本组合</td></tr>'
    disqualified_rows = "\n".join(_strategy_report_disqualified_row(row) for row in decision.get("disqualified_variants") or [])
    if not disqualified_rows:
        disqualified_rows = '<tr><td colspan="5" class="empty">暂无执行淘汰组合</td></tr>'
    return f"""<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{_html(title)}</title>
    <style>
      :root {{
        color-scheme: light;
        --text: #17202a;
        --muted: #657080;
        --line: #d9e0e8;
        --bg: #f5f7fa;
        --panel: #ffffff;
        --good: #0f7a4f;
        --bad: #b42318;
        --warn: #9a5b00;
      }}
      * {{ box-sizing: border-box; }}
      body {{
        margin: 0;
        font-family: Arial, "Microsoft YaHei", sans-serif;
        color: var(--text);
        background: var(--bg);
      }}
      main {{ max-width: 1280px; margin: 0 auto; padding: 24px; }}
      header {{ display: flex; justify-content: space-between; gap: 16px; align-items: flex-start; margin-bottom: 18px; }}
      h1 {{ margin: 0 0 8px; font-size: 28px; }}
      h2 {{ margin: 0 0 12px; font-size: 18px; }}
      p {{ margin: 4px 0; color: var(--muted); }}
      .stamp {{ text-align: right; font-size: 13px; color: var(--muted); }}
      .cards {{ display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 10px; margin-bottom: 14px; }}
      .card {{ background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 12px; min-height: 78px; }}
      .card span {{ display: block; color: var(--muted); font-size: 12px; margin-bottom: 8px; }}
      .card strong {{ display: block; font-size: 17px; line-height: 1.25; word-break: break-word; }}
      .panel {{ background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 14px; margin-top: 14px; }}
      table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
      th, td {{ border-bottom: 1px solid var(--line); padding: 8px 7px; text-align: left; vertical-align: top; }}
      th {{ color: var(--muted); font-weight: 600; background: #f8fafc; position: sticky; top: 0; }}
      .table-wrap {{ overflow-x: auto; }}
      .mono {{ font-family: ui-monospace, SFMono-Regular, Consolas, monospace; }}
      .muted {{ color: var(--muted); }}
      .good {{ color: var(--good); font-weight: 700; }}
      .bad {{ color: var(--bad); font-weight: 700; }}
      .warn {{ color: var(--warn); font-weight: 700; }}
      .empty {{ color: var(--muted); text-align: center; padding: 20px; }}
      .reason {{ max-width: 280px; line-height: 1.45; }}
      @media (max-width: 900px) {{
        main {{ padding: 14px; }}
        header {{ display: block; }}
        .stamp {{ text-align: left; margin-top: 8px; }}
        .cards {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
      }}
    </style>
  </head>
  <body>
    <main>
      <header>
        <div>
          <h1>{_html(title)}</h1>
          <p>{len(variants)} 组策略实验隔离 Paper 复盘。</p>
          <p>窗口：{_html(_format_report_window(window))}</p>
        </div>
        <div class="stamp">
          <div>生成时间：{_html(_format_report_time(generated_at))}</div>
          <div>数据源：{_html(str(report.get("db_dir") or "-"))}</div>
        </div>
      </header>
      <section class="cards">
        {_strategy_report_card("盈利状态", profit.get("status_label") or "-")}
        {_strategy_report_card("正式盈利胜出", profit.get("winner_combo") or "暂无")}
        {_strategy_report_card("当前盈利领先", profit.get("current_profit_leader_combo") or "暂无")}
        {_strategy_report_card("样本", f"{profit.get('ready_count') or 0} / {profit.get('total_count') or len(variants)}")}
        {_strategy_report_card("执行淘汰", str(profit.get("disqualified_count") or 0))}
      </section>
      <section class="panel">
        <h2>复盘结论</h2>
        <p>盈利口径：{_html(str(profit.get("reason") or "-"))}</p>
        <p>评分口径：{_html(str(decision.get("reason") or "-"))}</p>
        <p>正式决胜条件：未淘汰组合达到样本阈值，且最高净盈亏大于 0。当前 profitable_winner_ready={_html(str(profit.get("profitable_winner_ready")))}。</p>
      </section>
      <section class="panel">
        <h2>{len(variants)} 组合盈利排名</h2>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>排名</th><th>组合</th><th>定位</th><th>样本</th><th>净盈亏</th><th>ROI</th><th>胜率</th>
                <th>结算</th><th>官方</th><th>订单</th><th>成交率</th><th>评分</th><th>决策</th><th>目标代码</th>
                <th>报告契合</th><th>状态</th><th>原因</th>
              </tr>
            </thead>
            <tbody>{rows}</tbody>
          </table>
        </div>
      </section>
      <section class="panel">
        <h2>待补样本</h2>
        <div class="table-wrap">
          <table>
            <thead><tr><th>组合</th><th>样本状态</th><th>结算数</th><th>订单数</th><th>说明</th></tr></thead>
            <tbody>{missing_rows}</tbody>
          </table>
        </div>
      </section>
      <section class="panel">
        <h2>执行淘汰</h2>
        <div class="table-wrap">
          <table>
            <thead><tr><th>组合</th><th>原因</th><th>评分</th><th>结算数</th><th>订单/成交率</th></tr></thead>
            <tbody>{disqualified_rows}</tbody>
          </table>
        </div>
      </section>
    </main>
  </body>
</html>
"""


def _strategy_report_card(label: str, value: Any) -> str:
    return f'<div class="card"><span>{_html(label)}</span><strong>{_html(str(value))}</strong></div>'


def _strategy_report_row(row: dict[str, Any], fallback_rank: int) -> str:
    summary = row.get("recent_trades_summary") or {}
    orders = row.get("order_summary") or {}
    review = row.get("review_score") or {}
    rank = _rank_for_variant(row, fallback_rank)
    pnl = _number(summary.get("total_pnl"))
    pnl_class = "good" if pnl is not None and pnl > 0 else "bad" if pnl is not None and pnl < 0 else ""
    status_bits = []
    if review.get("eligible_for_decision"):
        status_bits.append("可决胜")
    if review.get("disqualified"):
        status_bits.append("执行淘汰")
    if row.get("last_error"):
        status_bits.append("运行异常")
    if row.get("official_broadcast_error"):
        status_bits.append("官方广播异常")
    return f"""
              <tr>
                <td class="mono">{_html(str(rank))}</td>
                <td><strong>{_html(str(row.get("combo") or row.get("variant_id") or "-"))}</strong><br><span class="muted mono">{_html(str(row.get("variant_id") or "-"))}</span></td>
                <td>{_html(str(row.get("role") or "-"))}</td>
                <td>{_html(str(review.get("sample_label") or "-"))}</td>
                <td class="{pnl_class}">{_html(_format_money(summary.get("total_pnl")))}</td>
                <td>{_html(_format_pct(summary.get("roi_pct")))}</td>
                <td>{_html(_format_pct(summary.get("win_rate")))}</td>
                <td>{_html(str(summary.get("settled_count") or 0))} / {_html(str(summary.get("total_count") or 0))}</td>
                <td>{_html(str(summary.get("official_count") or 0))}</td>
                <td>{_html(str(orders.get("total_count") or 0))}</td>
                <td>{_html(_format_pct(orders.get("fill_rate")))}</td>
                <td>{_html(_format_number(review.get("score"), 2))}</td>
                <td>{_html(str(review.get("decision") or "-"))}</td>
                <td>{_html(str(row.get("target_code_completion") or "-"))}</td>
                <td>{_html(str(row.get("target_report_alignment") or "-"))}</td>
                <td>{_html(" / ".join(status_bits) if status_bits else "-")}</td>
                <td class="reason">{_html("; ".join(str(item) for item in review.get("reasons") or []))}</td>
              </tr>"""


def _strategy_report_pending_row(row: dict[str, Any]) -> str:
    return f"""
              <tr>
                <td>{_html(str(row.get("combo") or row.get("variant_id") or "-"))}</td>
                <td>{_html(str(row.get("sample_label") or row.get("sample_status") or "-"))}</td>
                <td>{_html(str(row.get("settled_count") or 0))}</td>
                <td>{_html(str(row.get("order_count") or 0))}</td>
                <td>继续积累样本后再纳入正式决胜。</td>
              </tr>"""


def _strategy_report_disqualified_row(row: dict[str, Any]) -> str:
    order_text = f"{row.get('order_count') or 0} / {_format_pct(row.get('fill_rate'))}"
    return f"""
              <tr>
                <td>{_html(str(row.get("combo") or row.get("variant_id") or "-"))}</td>
                <td>{_html(str(row.get("reason") or "-"))}</td>
                <td>{_html(_format_number(row.get("score"), 2))}</td>
                <td>{_html(str(row.get("settled_count") or 0))}</td>
                <td>{_html(order_text)}</td>
              </tr>"""


def _rank_for_variant(row: dict[str, Any], fallback_rank: int) -> int:
    profit = row.get("profit_rank")
    try:
        return int(profit)
    except (TypeError, ValueError):
        return fallback_rank


def _format_report_window(window: dict[str, Any]) -> str:
    start_at = window.get("start_at")
    end_at = window.get("end_at")
    if start_at is None and end_at is None:
        return "全部历史"
    return f"{_format_report_time(start_at)} - {_format_report_time(end_at)}"


def _format_report_time(value: Any) -> str:
    parsed = _number(value)
    if parsed is None:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(parsed))


def _format_money(value: Any) -> str:
    parsed = _number(value)
    if parsed is None:
        return "-"
    prefix = "+" if parsed > 0 else ""
    return f"{prefix}${parsed:.2f}"


def _format_pct(value: Any) -> str:
    parsed = _number(value)
    if parsed is None:
        return "-"
    return f"{parsed:.2f}%"


def _format_number(value: Any, digits: int = 2) -> str:
    parsed = _number(value)
    if parsed is None:
        return "-"
    return f"{parsed:.{digits}f}"


def _number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _html(value: str) -> str:
    return html.escape(str(value), quote=True)


def _read_bool(payload: dict[str, Any], key: str) -> bool:
    if key not in payload:
        raise ValueError(f"{key} is required")
    value = payload[key]
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
    raise ValueError(f"{key} must be a boolean")


def _query_int(query: dict[str, list[str]], key: str, default: int, minimum: int, maximum: int) -> int:
    raw = query.get(key, [str(default)])[0]
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def _query_float_optional(query: dict[str, list[str]], key: str, minimum: float, maximum: float) -> float | None:
    raw = query.get(key, [""])[0]
    if raw in (None, ""):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be a number") from exc
    if value < minimum or value > maximum:
        raise ValueError(f"{key} must be between {minimum} and {maximum}")
    return value


def _query_choice(query: dict[str, list[str]], key: str, choices: set[str], default: str) -> str:
    raw = query.get(key, [default])[0]
    value = str(raw or default).strip().lower().replace("-", "_")
    if value not in choices:
        allowed = ", ".join(sorted(choices))
        raise ValueError(f"{key} must be one of {allowed}")
    return value


def _query_str_optional(query: dict[str, list[str]], key: str) -> str | None:
    raw = query.get(key, [""])[0]
    value = str(raw or "").strip()
    return value or None


def _query_bool_optional(query: dict[str, list[str]], key: str, default: bool) -> bool:
    raw = query.get(key, [None])[0]
    if raw in (None, ""):
        return default
    value = str(raw).strip().lower()
    if value in {"true", "1", "yes", "on"}:
        return True
    if value in {"false", "0", "no", "off"}:
        return False
    raise ValueError(f"{key} must be a boolean")


def _body_int(payload: dict[str, Any], key: str, minimum: int, maximum: int) -> int:
    if key not in payload:
        raise ValueError(f"{key} is required")
    try:
        value = int(payload[key])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be an integer") from exc
    if value < minimum or value > maximum:
        raise ValueError(f"{key} must be between {minimum} and {maximum}")
    return value


def _body_float(payload: dict[str, Any], key: str, minimum: float, maximum: float) -> float:
    if key not in payload:
        raise ValueError(f"{key} is required")
    try:
        value = float(payload[key])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be a number") from exc
    if value < minimum or value > maximum:
        raise ValueError(f"{key} must be between {minimum} and {maximum}")
    return value


def _body_float_optional(
    payload: dict[str, Any],
    key: str,
    minimum: float,
    maximum: float,
    default: float,
) -> float:
    if key not in payload:
        return default
    return _body_float(payload, key, minimum, maximum)


def _body_bool_optional(payload: dict[str, Any], key: str, default: bool) -> bool:
    if key not in payload:
        return default
    value = payload[key]
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
    raise ValueError(f"{key} must be a boolean")


def _body_choice(payload: dict[str, Any], key: str, choices: set[str], default: str) -> str:
    raw = payload.get(key, default)
    value = str(raw or default).strip().lower().replace("-", "_")
    if value not in choices:
        allowed = ", ".join(sorted(choices))
        raise ValueError(f"{key} must be one of {allowed}")
    return value


def _fetch_polymarket_status_payload() -> dict[str, Any]:
    request = urllib.request.Request(POLYMARKET_STATUS_URL, headers=POLYMARKET_STATUS_HEADERS)
    started_at = time.time()
    try:
        with urllib.request.urlopen(request, timeout=POLYMARKET_STATUS_TIMEOUT_SECONDS) as response:
            status_code = getattr(response, "status", None)
            if status_code is None and hasattr(response, "getcode"):
                status_code = response.getcode()
            status_code = int(status_code or 200)
            if status_code >= 400:
                raise RuntimeError(f"HTTP {status_code}")
            data = response.read(POLYMARKET_STATUS_MAX_BYTES + 1)
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise RuntimeError(f"request failed: {reason}") from exc
    if len(data) > POLYMARKET_STATUS_MAX_BYTES:
        raise RuntimeError("response too large")
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("invalid json") from exc
    if not isinstance(raw, dict):
        raise RuntimeError("status payload must be an object")
    payload = _normalize_polymarket_status_payload(raw, fetched_at=time.time())
    payload["latency_ms"] = round((time.time() - started_at) * 1000, 2)
    return payload


def _normalize_polymarket_status_payload(raw: dict[str, Any], fetched_at: float) -> dict[str, Any]:
    page_raw = raw.get("page") if isinstance(raw.get("page"), dict) else {}
    incidents_raw = raw.get("activeIncidents") if isinstance(raw.get("activeIncidents"), list) else []
    incidents: list[dict[str, str]] = []
    for item in incidents_raw:
        if not isinstance(item, dict):
            continue
        incidents.append(
            {
                "id": _status_text(item.get("id")),
                "impact": _status_text(item.get("impact")),
                "name": _status_text(item.get("name")),
                "started": _status_text(item.get("started")),
                "status": _status_text(item.get("status")),
                "updatedAt": _status_text(item.get("updatedAt")),
                "url": _status_text(item.get("url")),
            }
        )
    status = _status_text(page_raw.get("status")).upper() or "UNKNOWN"
    page = {
        "name": _status_text(page_raw.get("name")) or "Polymarket",
        "url": _status_text(page_raw.get("url")) or POLYMARKET_STATUS_PAGE_URL,
        "status": status,
    }
    return {
        "ok": True,
        "source_url": POLYMARKET_STATUS_URL,
        "fetched_at": fetched_at,
        "page": page,
        "activeIncidents": incidents,
        "incident_count": len(incidents),
        "summary_status": status,
    }


def _polymarket_status_response(payload: dict[str, Any], cached: bool, stale: bool) -> dict[str, Any]:
    checked_at = time.time()
    fetched_at = payload.get("fetched_at")
    try:
        cache_age = max(0.0, checked_at - float(fetched_at)) if fetched_at is not None else None
    except (TypeError, ValueError):
        cache_age = None
    # 前端只展示这份稳定契约，官方字段抖动时也能定位是缓存、过期还是拉取失败。
    return {
        **payload,
        "page": dict(payload.get("page") or {}),
        "activeIncidents": [dict(row) for row in payload.get("activeIncidents") or [] if isinstance(row, dict)],
        "checked_at": checked_at,
        "cached": cached,
        "stale": stale,
        "cache_age_seconds": cache_age,
    }


def _polymarket_status_error_payload(message: str, checked_at: float) -> dict[str, Any]:
    return {
        "ok": False,
        "source_url": POLYMARKET_STATUS_URL,
        "fetched_at": None,
        "checked_at": checked_at,
        "cached": False,
        "stale": False,
        "cache_age_seconds": None,
        "error": message,
        "page": {"name": "Polymarket", "url": POLYMARKET_STATUS_PAGE_URL, "status": "UNKNOWN"},
        "activeIncidents": [],
        "incident_count": 0,
        "summary_status": "UNKNOWN",
    }


def _status_text(value: Any) -> str:
    return str(value or "").strip()


def _dashboard_bot(settings: Settings) -> PaperTradingBot:
    store = TradeStore(settings.db_path, settings.initial_balance)
    bot = PaperTradingBot(settings, store)
    if bot.managed_live is not None:
        from .copy_accounts import CopyAccounts
        bot.managed_live.copy_live = CopyAccounts(bot.managed_live)
    return bot


def build_app(settings: Settings | None = None) -> tuple[DashboardServer, PaperTradingBot]:
    bot = _dashboard_bot(settings or load_settings())
    server = DashboardServer(("127.0.0.1", 8787), Handler, bot)
    return server, bot


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the polybot2other paper trading dashboard")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args(argv)

    bot = _dashboard_bot(load_settings())
    server = DashboardServer((args.host, args.port), Handler, bot)
    stop_event = threading.Event()
    from .service_continuity import ServiceContinuity
    import os
    def recover_runtime(gap):
        if bot.managed_live is not None:bot.managed_live.recover_after_interruption(gap)
    continuity=ServiceContinuity(os.environ.get("POLYBOT2OTHER_KEEP_AWAKE","").lower() in ("1","true","yes","on"),recover_runtime)
    bot.service_continuity=continuity

    def _stop(_signum, _frame) -> None:
        if stop_event.is_set():
            return
        stop_event.set()
        # shutdown() waits for serve_forever(), so it must run off the main thread.
        threading.Thread(target=server.shutdown, name="polybot2other-shutdown", daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    continuity.start()
    try:
        bot.start()
        print(f"polybot2other dashboard: http://{args.host}:{args.port}", flush=True)
        server.serve_forever()
    finally:
        bot.stop()
        continuity.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
