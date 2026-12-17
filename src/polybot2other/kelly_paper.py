"""Independent forward Kelly experiment. Never loads credentials or writes MAIN-R1."""
from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timezone, timedelta
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import signal
import tempfile
import threading
import time

from . import main_r1_paper as r1
from .kelly_entry import POLICY as ENTRY_POLICY, EntryWatches, plan_watch, review_watch
from .kelly_pullback_shadow import PullbackShadow
from .main_r1_feed import R1TrialFeed
from .main_r1_execution import _fee_safe_ceiling
from .managed_live_client import number
from .optimized_main import StrictTwapMarketClient
from .paper_execution import ExecutionPolicy, buy_terms, checked_info, sweep_book
from .strategy import RealBtcFiveMinuteStrategy
from .split_settings import read_paper_limit
from .paper_kelly_budget_policy import verify_upgrade

KEY = "KELLY_R1_PAPER_V1"
LABEL = "KELLY-R1 · 凯利稳健版"
ACCOUNTS = {"fixed": ("固定小仓位", None), "kelly_010": ("0.1 凯利", .1), "kelly_025": ("0.25 凯利", .25)}
LOG = logging.getLogger(__name__)


class KellyPublicExchange(r1.PublicExchange):
    """Read public V1/V2 order books for the three simulated wallets."""

    def observation_book(self, token_id):
        response = self._reader.http.get(self._reader.settings.clob_url.rstrip("/") + "/book",
                                         params={"token_id": token_id})
        received = time.time()*1000
        response.raise_for_status()
        raw = response.json()
        if raw.get("version") not in (None, "", "ctf", "v1", "v2") or str(raw["asset_id"]) != str(token_id):
            raise ValueError("模拟盘口版本或代币不匹配")
        stamp = number(raw["timestamp"])
        if not 0 <= received-stamp <= 3000:
            raise ValueError("模拟盘口已过期")
        tick, minimum = str(raw["tick_size"]), number(raw["min_order_size"])
        if tick not in {"0.1", "0.01", "0.001", "0.0001"} or minimum <= 0:
            raise ValueError("模拟盘口交易规则无效")
        book = {"token_id": str(token_id), "condition_id": raw["market"], "source_ms": stamp,
                "received_ms": received, "updated_at_ms": stamp, "min_order_size": minimum, "tick_size": tick}
        for side in ("bids", "asks"):
            if not isinstance(raw[side], list):
                raise ValueError("模拟盘口缺少档位")
            levels = {}
            for level in raw[side]:
                price, size = number(level["price"]), number(level["size"])
                if not 0 < price < 1 or price in levels:
                    raise ValueError("模拟盘口档位价格无效")
                if size:
                    levels[price] = size
            book[side] = [{"price": p, "size": levels[p]} for p in sorted(levels, reverse=side=="bids")]
        bid = book["best_bid"] = book["bids"][0]["price"] if book["bids"] else None
        ask = book["best_ask"] = book["asks"][0]["price"] if book["asks"] else None
        if ask is not None and bid is not None and bid >= ask:
            raise ValueError("模拟盘口买卖交叉")
        return book

    def rest_book(self, token_id):
        book = self.observation_book(token_id)
        if not book["bids"] or not book["asks"]:
            raise ValueError("模拟交易需要双边盘口")
        return book


class KellyFeed(R1TrialFeed):
    def publish(self, market, quotes):
        matching = {side: book for side, book in quotes.items()
                    if not book.get("condition_id") or book["condition_id"] == market.condition_id}
        return super().publish(market, matching)


def validate_config(value):
    copied = deepcopy(value)
    if not isinstance(copied, dict) or copied.get("strategy_id") != KEY:
        raise ValueError("KELLY-R1 requires its own PAPER_ONLY configuration")
    copied["strategy_id"] = r1.KEY
    r1.validate_config(copied)
    copied["strategy_id"] = KEY
    return copied


def build_settings(config, root):
    config = validate_config(config)
    original = {**config, "strategy_id": r1.KEY}
    return r1.build_settings(original, root)


def fingerprint():
    result = r1.runtime_fingerprint()
    directory = Path(__file__).parent
    # The observer runs in a separate image and never enters the three formal wallets' decisions.
    for filename in ("kelly_paper.py", "kelly_model.py", "kelly_execution.py", "kelly_web.py",
                     "paper_kelly_budget_policy.py", "split_settings.py", "kelly_entry.py", "main_r1_feed.py",
                     "kelly_pullback_shadow.py"):
        result["source_sha256"]["src/polybot2other/" + filename] = hashlib.sha256(
            (directory / filename).read_bytes()).hexdigest()
    return result


def campaign(root, config, now):
    from .kelly_model import POLICY_VERSION
    frozen = {"config": validate_config(config), "runtime": fingerprint(), "model_policy": POLICY_VERSION,
              "execution_policy": r1.POLICY, "risk_template": r1.RISK_TEMPLATE,
              "accounts": {k: {"label": v[0], "fraction": v[1]} for k, v in ACCOUNTS.items()},
              "signal_family": "MAIN", "opportunity_policy": "first-main-signal-with-spot-confirmed-pullback-v3",
              "shadow_policy": "paired-pullback-repricing-v1"}
    digest = hashlib.sha256(json.dumps(frozen, sort_keys=True, allow_nan=False).encode()).hexdigest()
    path = root / "campaign.json"
    if path.exists():
        if path.is_symlink() or path.stat().st_nlink != 1:
            raise ValueError("Campaign must be an independent regular file")
        saved = r1.read_json(path)
        if not all(type(saved.get(k)) in (int, float) and math.isfinite(saved[k]) for k in ("created_at", "start_at")):
            raise ValueError("Invalid campaign timestamps")
        if any(saved.get(k) != v for k, v in frozen.items()) or saved.get("config_id") != digest:
            verify_upgrade(root, saved, frozen)
        return saved
    if any(p.name != "writer.lock" for p in root.iterdir()):
        raise ValueError("A new Kelly run needs an empty directory")
    saved = {**frozen, "config_id": digest, "created_at": now, "start_at": math.ceil(now/300)*300}
    fd, temp = tempfile.mkstemp(prefix="campaign-", dir=root)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(saved, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush(); os.fsync(stream.fileno())
        os.link(temp, path)
    finally:
        os.unlink(temp)
    return saved


class KellyRunner:
    def __init__(self, source, data_dir, config, *, clock=time.time,
                 feed_factory=KellyFeed, exchange_factory=KellyPublicExchange,
                 engine_factory=None, model_factory=None, resolver_factory=StrictTwapMarketClient,
                 limit_file=Path("/paper-settings/settings.json")):
        from .kelly_execution import KellyExecution, KEY_FIXED, KEY_010, KEY_025
        from .kelly_model import KellyModel
        self.clock, self.stop = clock, threading.Event()
        self.limit_file = Path(limit_file)
        self.threads, self.wallets, self.engines = [], {}, {}
        self.feed = self.exchange = self.model = self.writer_lock = None
        self.shadow = None
        self._started = self._closed = False
        self.lock = threading.RLock()
        self.poll_local = threading.local()
        self.errors, self.retry = {}, {}
        self.last_step = None
        self.last_signal = {"side": "NO_TRADE", "reason": "等待同源官方行情"}
        self.latest_opportunity = None
        self.source, self.root = r1.validate_paths(source, data_dir)
        self.settings = build_settings(config, self.root)
        self.signal_engine = RealBtcFiveMinuteStrategy(self.settings)
        try:
            self.writer_lock = r1.WriterLock(self.root)
            self.run = campaign(self.root, config, clock())
            self.exchange = exchange_factory(self.settings)
            self.feed = feed_factory(self.source, self.exchange)
            self.resolver = resolver_factory(self.settings, self.feed.references)
            self.model = (model_factory or KellyModel)(self.root/"probabilities.sqlite3", clock=clock)
            self.watches = EntryWatches(self.model)
            self.shadow = PullbackShadow(self.root/"pullback-shadow.sqlite3", started_at=clock(),
                                         min_edge=self.settings.min_edge,
                                         policy=ExecutionPolicy(**self.run["execution_policy"]))
            engine_factory = engine_factory or KellyExecution
            for name, ident in zip(ACCOUNTS, (KEY_FIXED, KEY_010, KEY_025)):
                path = self.root/name/"paper.sqlite3"
                if path.parent.is_symlink() or not path.resolve().is_relative_to(self.root):
                    raise ValueError("Kelly ledger escaped the independent data directory")
                self.wallets[name] = wallet = r1.Wallet(path, self.feed, self.stop, expected_id=ident)
                cfg = {"revision": 1, "mode": "PAPER_ONLY", "live_enabled": False,
                       "config_id": self.run["config_id"], "base_main": self.run["config"]["base_main"],
                       "strategies": {ident: {"enabled": True, "stake_dollars": 5,
                          "max_open_trades": 2, "max_daily_loss": 0, **r1.MODES}}}
                self.engines[name] = engine_factory(wallet, ident, replace(self.settings, db_path=path),
                    frame_reader=self._frame, info_reader=self.exchange.market_info,
                    book_reader=self.exchange.rest_book, config_reader=lambda v=cfg: deepcopy(v),
                    feed=self.feed, policy=ExecutionPolicy(**self.run["execution_policy"]),
                    clock=clock, fraction=ACCOUNTS[name][1])
        except BaseException:
            self.close()
            raise

    def _frame(self):
        return getattr(self.poll_local, "frame", None) or self.feed.capture()

    def _drive_once(self):
        raw = self.feed.capture()
        now = self.clock()
        self.watches.expire(now)
        self.watches.dispatch(self._submit)
        self.last_step = now
        if not r1.common_inputs_ready(raw, now):
            if raw.market and raw.market.started_at <= now < raw.market.ends_at and hasattr(self.feed, "refresh_missing"):
                self.feed.refresh_missing(raw, now)
            self.last_signal = {"side": "NO_TRADE", "reason": raw.error or "等待完整新鲜的参考价与双侧盘口"}
            return
        if now < self.run["start_at"] or raw.market.started_at < self.run["start_at"]:
            return
        watch = self.watches.waiting(raw.market.round_id)
        if not watch and self.model.get(raw.market.round_id) is not None:
            return
        info = checked_info(self.exchange.market_info(raw.market))
        first = self.engines["fixed"]
        frame = first._frame(self.feed.capture(), info)
        now = self.clock()
        if (not r1.common_inputs_ready(frame, now) or frame.market.round_id != raw.market.round_id
                or frame.market.started_at < self.run["start_at"]):
            return
        if watch:
            status, reason, opportunity = review_watch(watch, frame, info, self.settings, now)
            self.last_signal = {"side": watch["origin"]["side"], "reason": reason}
            if opportunity is not None:
                try:
                    opportunity["paper_limit"] = min(opportunity["paper_limit"], float(read_paper_limit(self.limit_file)))
                except (OSError, ValueError):
                    return
            if status != "WAITING":
                self.watches.finish(frame.market.round_id, status, now, frame=frame, info=info, opportunity=opportunity)
                self.watches.dispatch(self._submit)
            return
        end = frame.market.ends_at
        if not end-self.settings.max_time_left_seconds <= frame.observed_at < end-self.settings.min_time_left_seconds:
            return
        main = self.run["config"]["base_main"]
        signal = self.signal_engine.signal(frame.strategy_input(),
            market_data_mode=main["market_data_mode"], price_source_mode=main["price_source_mode"],
            anti_bot_guard_mode=main["anti_bot_guard_mode"])
        self.last_signal = asdict(signal)
        if signal.side not in ("Up", "Down"):
            return
        ceiling = round(min(self.settings.max_entry_price,
            max(signal.entry_price, signal.confidence-self.settings.min_edge)), 4)
        ceiling = _fee_safe_ceiling(signal.confidence, self.settings.min_edge, ceiling, info)
        book = frame.quotes[signal.side]
        if ceiling is None or book["best_ask"] > ceiling+1e-12:
            self.last_signal = {**asdict(signal), "side": "NO_TRADE", "reason": "MAIN 原信号的官方含费优势不足"}
            return
        terms = buy_terms(5., ceiling, info, book)
        quote = sweep_book(book, "BUY", terms["limit"], info, notional_budget=terms["notional_budget"])
        if not quote["full"] or quote["shares"] <= 0:
            return
        cost = quote["cash"]/quote["shares"]
        if signal.confidence-cost+1e-12 < self.settings.min_edge:
            return
        row = self.model.observe(frame.market.round_id, signal.side, signal.confidence,
            frame.market.ends_at-frame.observed_at, frame.observed_at, frame.market.ends_at,
            cost, signal_family="MAIN", snapshot_id=frame.snapshot_id,
            provenance={"config_id": self.run["config_id"], "signal": asdict(signal),
                        "market": asdict(frame.market), "fee_rate": info["fee_rate"],
                        "fee_exponent": info["fee_exponent"], "quote": quote})
        probability = row.get("prediction", row)
        opportunity = {"opportunity_id": frame.market.round_id, "round_id": frame.market.round_id,
            "side": signal.side, "raw_score": signal.confidence, "signal": asdict(signal),
            "snapshot_id": frame.snapshot_id, "decision_at": frame.observed_at,
            "ceiling": ceiling, "quote_cost": cost, "probability": probability, "entry_monitor_policy": ENTRY_POLICY}
        # Read once so all three accounts size the same opportunity under the
        # same all-in cap even if the user saves another value mid-submission.
        try:
            opportunity["paper_limit"] = float(read_paper_limit(self.limit_file))
        except (OSError, ValueError):
            opportunity["paper_limit_error"] = True
        with self.lock:
            self.latest_opportunity = deepcopy(opportunity)
        watch = plan_watch(opportunity, frame, info, self.settings, self.clock())
        if watch:
            self.watches.begin(watch)
            return
        self._submit(frame, info, opportunity)

    def _submit(self, frame, info, opportunity):
        with self.lock:
            self.latest_opportunity = deepcopy(opportunity)
        completed = True
        if opportunity.get("entry_policy") == ENTRY_POLICY:
            self._shadow_call("capture", self.shadow.capture, frame, info, opportunity, self.clock())
            completed = "pullback_shadow_capture" not in self.errors
        for name, engine in self.engines.items():
            try:
                engine.submit_opportunity(frame, info, opportunity)
                self.errors.pop(name, None)
            except Exception as exc:
                completed = False
                self.errors[name] = type(exc).__name__
                LOG.error("Kelly %s opportunity failed (%s)", name, type(exc).__name__)
        self.last_step = self.clock()
        return completed

    def _shadow_call(self, key, method, *args):
        # A research-ledger failure must never replay or suppress a formal wallet's order.
        key = "pullback_shadow_" + key
        try:
            result = method(*args)
        except Exception as exc:
            with self.lock:
                if key not in self.errors:
                    LOG.exception("Kelly pullback comparison unavailable (%s)", key)
                self.errors[key] = type(exc).__name__
            return None
        with self.lock:
            self.errors.pop(key, None)
        return result

    def _drive(self):
        while not self.stop.is_set():
            try:
                self._drive_once(); self.errors.pop("signal", None)
            except Exception as exc:
                self.errors["signal"] = type(exc).__name__
                LOG.warning("Kelly signal unavailable (%s)", type(exc).__name__)
            self.stop.wait(self.settings.tick_seconds)

    def _poll_once(self):
        # Every account sees the same captured arrival-depth frame in this cycle.
        self.poll_local.frame = self.feed.capture()
        try:
            for name, engine in self.engines.items():
                try:
                    engine.poll(); self.errors.pop(name+"_poll", None)
                except Exception as exc:
                    self.errors[name+"_poll"] = type(exc).__name__
            self._shadow_call("poll", self.shadow.poll, self.poll_local.frame, self.clock(),
                              getattr(self.feed, "request_arrival_book", None))
        finally:
            del self.poll_local.frame

    def _poll(self):
        while not self.stop.is_set():
            try:
                self._poll_once(); self.errors.pop("poll", None)
            except Exception as exc:
                self.errors["poll"] = type(exc).__name__
            self.stop.wait(.1)

    def _settle_once(self):
        now = self.clock()
        due = set(self.model.pending_rounds(now))
        for engine in self.engines.values():
            with engine.store._lock:
                due.update(r[0] for r in engine.store.conn.execute("""SELECT DISTINCT t.round_id
                    FROM trades t JOIN market_rounds m USING(round_id) WHERE t.status='OPEN' AND m.ends_at<=?""", (now,)))
        for rid in sorted(due):
            if self.stop.is_set():
                break
            if self.retry.get(rid, 0) > self.clock():
                continue
            self.retry[rid] = self.clock()+15
            result = self.resolver.get_resolution(rid)
            if not r1.official_resolution(rid, result):
                continue
            self.model.resolve(rid, result["outcome"], self.clock(), source="Gamma:outcomePrices")
            for engine in self.engines.values():
                with engine.lock:
                    engine.store.settle_round_outcome(rid, result["outcome"], self.clock(),
                        result.get("final_price"), result.get("target_price"), "polymarket_official")
        self.retry = {k: v for k, v in self.retry.items() if k in due}
        self._shadow_call("settlement", self._settle_shadow, now)

    def _settle_shadow(self, now):
        for rid in self.shadow.pending_labels(now):
            row = self.model.get(rid)
            if row and row["outcome"] is not None and row["label_source"] == "Gamma:outcomePrices":
                self.shadow.settle(rid, row["outcome"], row["label_observed_at"], row["label_source"])

    def _settle(self):
        while not self.stop.is_set():
            try:
                self._settle_once(); self.errors.pop("settlement", None)
            except Exception as exc:
                self.errors["settlement"] = type(exc).__name__
                LOG.warning("Kelly official settlement unavailable (%s)", type(exc).__name__)
            self.stop.wait(4)

    def start(self):
        if self._started or self._closed:
            raise RuntimeError("Kelly runner cannot start twice or after close")
        self.feed.start(); self._started = True
        for task in (self._drive, self._poll, self._settle):
            thread = threading.Thread(target=task, name="kelly"+task.__name__, daemon=True)
            self.threads.append(thread); thread.start()

    def _account_snapshot(self, name):
        engine = self.engines[name]
        execution = engine.snapshot()
        with engine.store._lock:
            account = engine.store.account()
            trades = [dict(r) for r in engine.store.conn.execute("SELECT round_id,status,stake,pnl,settled_at FROM trades ORDER BY settled_at,id")]
        closed = [t for t in trades if t["status"] == "SETTLED"]
        profits, days = {}, {}
        for trade in closed:
            profits[trade["settled_at"]] = profits.get(trade["settled_at"], 0)+trade["pnl"]
            day = datetime.fromtimestamp(trade["settled_at"], timezone(timedelta(hours=8))).date().isoformat()
            days[day] = days.get(day, 0)+trade["pnl"]
        equity = peak = drawdown = 0.
        for _, pnl in sorted(profits.items()):
            equity += pnl; peak = max(peak, equity); drawdown = max(drawdown, peak-equity)
        wins = sum(t["pnl"] > 0 for t in closed)
        return {"key": name, "label": ACCOUNTS[name][0], "strategy_id": engine.strategy_id,
            "initial_balance": account["initial_balance"], "cash_balance": account["cash_balance"],
            "realized_pnl": account["realized_pnl"], "open_cost": sum(t["stake"] for t in trades if t["status"] == "OPEN"),
            "trade_count": len(trades), "settled_rounds": len(closed), "wins": wins,
            "win_rate": wins/len(closed)*100 if closed else None, "max_drawdown": drawdown,
            "worst_day_pnl": min(days.values()) if days else None, "execution": execution,
            "risk": {"checkpoint": execution.get("risk"), "state": execution.get("risk_state")},
            "sizing": execution.get("kelly", execution.get("sizing", {}))}

    def _comparison(self):
        """Same frozen, probability-qualified opportunities with complete evidence.

        Known minimum-size/risk skips are zero allocations, never zero-cost wins.
        Missing attempts, unknown orders and unfinished settlements are excluded
        and counted, so incomplete execution cannot silently improve the result.
        """
        with self.model.lock:
            candidates = [dict(r) for r in self.model.conn.execute(
                "SELECT round_id,ends_at,outcome,prediction_json FROM kelly_probability_observations ORDER BY ends_at")]
        eligible = [r for r in candidates if json.loads(r["prediction_json"]).get("ready")]
        completed_watches = self.watches.terminal_skips()
        arms = {}
        for name, engine in self.engines.items():
            with engine.store._lock:
                db = engine.store.conn
                attempts = {r["round_id"]: dict(r) for r in db.execute(
                    "SELECT round_id,status,order_id,detail_json FROM kelly_opportunities")}
                phases = {r[0]: r[1] for r in db.execute("SELECT order_id,phase FROM paper_sim_orders")}
                trades = {r["round_id"]: dict(r) for r in db.execute(
                    "SELECT round_id,status,pnl,stake FROM trades")}
            arms[name] = (attempts, phases, trades)
        matched = []
        for row in eligible:
            if row["outcome"] is None:
                continue
            results = {}
            for name, (attempts, phases, trades) in arms.items():
                attempt = attempts.get(row["round_id"])
                if attempt is None:
                    if row["round_id"] in completed_watches and row["round_id"] not in trades:
                        results[name] = {"pnl": 0., "cost": 0., "entered": False}
                        continue
                    break
                trade = trades.get(row["round_id"])
                phase = phases.get(attempt["order_id"])
                if trade and trade["status"] == "SETTLED" and phase in ("FILLED", "PARTIAL"):
                    results[name] = {"pnl": trade["pnl"], "cost": trade["stake"], "entered": True}
                elif not trade and ((attempt["status"] == "SKIPPED" and attempt["order_id"] is None
                        and json.loads(attempt["detail_json"]).get("skip_class") == "policy") or phase == "CANCELED"):
                    results[name] = {"pnl": 0., "cost": 0., "entered": False}
                else:
                    break
            if len(results) == len(ACCOUNTS):
                matched.append((row, results))
        rows = []
        for name in ACCOUNTS:
            selected = [result[name] for _, result in matched]
            equity = peak = drawdown = 0.
            days = {}
            for row, result in matched:
                value = result[name]["pnl"]
                equity += value; peak = max(peak, equity); drawdown = max(drawdown, peak-equity)
                day = datetime.fromtimestamp(row["ends_at"], timezone(timedelta(hours=8))).date().isoformat()
                days[day] = days.get(day, 0)+value
            entered = sum(v["entered"] for v in selected)
            wins = sum(v["pnl"] > 0 for v in selected)
            rows.append({"key": name, "label": ACCOUNTS[name][0], "pnl": equity,
                "settled_trades": entered, "win_rate": 100*wins/entered if entered else None,
                "no_entry": len(selected)-entered, "drawdown": drawdown,
                "worst_day_pnl": min(days.values()) if days else None})
        return {"opportunities": len(candidates), "qualified_opportunities": len(eligible),
            "complete_opportunities": len(matched), "incomplete_opportunities": len(eligible)-len(matched),
            "rows": rows, "note": "三个独立虚拟钱包，不相加。共同对照仅纳入概率已通过、官方已结且三账户均有完整执行证据的同一批机会。明确跳过为零分配；未知、缺失和未结排除并计数。各账户金额不同，按各自深度和费用成交，不将利润线性放大。共同表按市场结束日分组，回撤仅为已实现回撤。"}

    def snapshot(self):
        frame = self.feed.capture(); now = self.clock()
        accounts = [self._account_snapshot(k) for k in ACCOUNTS]
        model = self.model.snapshot()
        with self.lock:
            opportunity = deepcopy(self.latest_opportunity)
        blocked = any(a["execution"].get("unknown_order_count", 0)
                      or (a["execution"].get("risk_state") or {}).get("persistent_halts") for a in accounts)
        ready = r1.common_inputs_ready(frame, now)
        probability = (opportunity or {}).get("probability", {})
        state = ("execution_blocked" if blocked else "waiting_start" if now < self.run["start_at"]
                 else "waiting_data" if not ready else "paper_active" if probability.get("ready") else "probability_learning")
        return {"strategy_id": KEY, "name": LABEL, "mode": "PAPER_ONLY", "live_enabled": False,
            "state": state, "as_of": now, "start_at": self.run["start_at"], "last_step": self.last_step,
            "config_id": self.run["config_id"], "runtime": self.run["runtime"],
            "errors": dict(self.errors), "feed": {"ready": ready, "error": frame.error,
                "round_id": getattr(frame.market, "round_id", None), "last_error": self.feed.last_error},
            "last_signal": deepcopy(self.last_signal), "model": model, "latest_opportunity": opportunity,
            "accounts": accounts, "comparison": self._comparison(), "entry_watch": self.watches.snapshot(),
            "pullback_shadow": self._shadow_call("snapshot", self.shadow.snapshot)}

    def close(self):
        if self._closed:
            return
        self.stop.set()
        deadline = time.monotonic()+35
        for thread in self.threads:
            thread.join(timeout=max(0, deadline-time.monotonic()))
        if any(t.is_alive() for t in self.threads):
            raise RuntimeError("Kelly workers still own ledger resources")
        if self.feed is not None:
            self.feed.close()
        for wallet in self.wallets.values():
            wallet.store.conn.close()
        if self.model is not None:
            self.model.close()
        if self.shadow is not None:
            self.shadow.close()
        if self.exchange is not None:
            self.exchange.close()
        if self.writer_lock is not None:
            self.writer_lock.close()
        self._closed = True


def main(argv=None):
    from .kelly_web import serve
    parser = argparse.ArgumentParser(description="Independent KELLY-R1 Paper only; MAIN-R1 unchanged")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1", choices=("127.0.0.1", "::1", "localhost"))
    parser.add_argument("--port", type=int, default=8799)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("Invalid port")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    instance = server = None
    try:
        instance = KellyRunner(args.source, args.data_dir, r1.read_json(args.config))
        server = serve((args.host, args.port), instance.snapshot)
        def stop(*_):
            instance.stop.set()
            threading.Thread(target=server.shutdown, daemon=True).start()
        for kind in (signal.SIGINT, signal.SIGTERM):
            signal.signal(kind, stop)
        instance.start()
        LOG.info("KELLY-R1 PAPER_ONLY ready at http://%s:%s", args.host, args.port)
        server.serve_forever()
    finally:
        if server is not None:
            server.server_close()
        if instance is not None:
            instance.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
