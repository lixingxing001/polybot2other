"""Real-wallet Tsamam copy execution. The paper collector supplies leader activity only."""

import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import suppress
from decimal import Decimal
from http.client import HTTPException

from .copy_ledger import FOLLOW_SECS, PORTFOLIO_TTL, proportional_buy
from .copy_live_ledger import PENDING, CopyLiveLedger, live_capital_limits
from .copy_market import SCALE, STRATEGY, WALLET, CopyFeed
from .managed_live_recovery import response_acceptance_evidence


def _units(value):
    amount = Decimal(str(value)) * SCALE
    if not amount.is_finite() or amount < 0 or amount != amount.to_integral_value():
        raise ValueError("金额精度无效")
    return int(amount)


def _source_equity(data, now, wallet=WALLET):
    source = data.get("source") or {}
    if (
        data.get("strategy") != STRATEGY
        or data.get("wallet") != wallet
        or data.get("mode") != "PAPER_ONLY"
        or data.get("feed_error")
        or not 0 <= now - data.get("last_poll", 0) <= 15
        or not 0 <= now - source.get("at", 0) <= PORTFOLIO_TTL
        or not isinstance(data.get("recent"), list)
        or any(type(source.get(k)) is not int or source[k] < 0 for k in ("cash", "marked"))
    ):
        return 0
    return source["cash"] + source["marked"]


class CopyLiveWorker:
    def __init__(self, runner, leader_reader, *, path=None, broker=None, clock=time.time, payout_reader=None,
                 source_wallet=WALLET, source_name="Tsamam", accounts=None):
        self.runner = runner
        self.clock = clock
        self.leader_reader = leader_reader
        self.source_wallet = source_wallet
        self.source_name = source_name
        self.accounts = accounts
        if broker is None:
            from .copy_live_broker import CopyLiveBroker

            broker = CopyLiveBroker(runner.exchange)
        self.broker = broker
        self.payout_reader = payout_reader or CopyFeed().payout
        self.ledger = CopyLiveLedger(path or runner.path / "tsamam-live.sqlite3")
        self._since = clock()
        self._stop = threading.Event()
        self._step_lock = threading.Lock()
        self._thread = None
        self._payout_seen = {}

    def status(self):
        return self.ledger.status()

    def reservations(self, wallet_read_started_at):
        return self.ledger.reservations(wallet_read_started_at)

    def _manual_access(self):
        if self._stop.is_set() or self.runner._stop.is_set() or not self.runner.process_lock.locked:
            raise ValueError("实盘执行进程未就绪")
        reason = self.runner._access_block(require_wallet=True, require_btc_feed=False)
        if reason:
            raise ValueError(reason)
        if self.accounts and self.accounts.peer_pending(self.source_wallet):
            raise ValueError("其他跟单账户有委托待核对，请等成交确认后再操作")
        return self.runner.exchange.identity

    def _sell_position(self, db, token, identity):
        wallet = db.execute("SELECT wallet FROM control").fetchone()[0]
        if not identity or identity != wallet:
            raise ValueError("真实钱包与跟单账本不一致")
        position = self.ledger.sell_position(db, token)
        if self.accounts:
            position["peer_qty"] = self.accounts.wallet_sync.peer_shares(self.source_wallet, token, position["qty"])
            if position["peer_qty"] is None:
                raise ValueError("钱包实际持仓或跟单账户归属待核对")
        return position

    @staticmethod
    def _manual_quote_call(method, *args):
        from .copy_live_broker import CopyUnsupported, CopyWait

        try:
            return method(*args)
        except (CopyUnsupported, CopyWait):
            raise
        except Exception:  # noqa: BLE001 -- SDK errors can contain private request details.
            raise ValueError("卖出盘口或交易所授权暂时无法核实，请重新获取报价") from None

    def manual_sell_preview(self, token):
        if not isinstance(token, str) or not 0 < len(token) <= 128:
            raise ValueError("无效的持仓代币")
        identity = self._manual_access()
        with self.ledger.connection() as db:
            db.execute("BEGIN")
            pos = self._sell_position(db, token, identity)
        quote = self._manual_quote_call(self.broker.preview_manual_sell, pos)
        if (
            quote["token"] != token
            or quote["position_qty"] != pos["qty"]
            or quote["position_basis"] != pos["basis"]
            or not 0 < quote["qty"] <= pos["qty"]
            or not 0 < quote["limit_price"] < SCALE
            or quote["net"] <= 0
        ):
            raise ValueError("持仓与卖出报价不一致，请重新获取报价")
        quote_id = secrets.token_hex(16)
        with self.ledger.connection(write=True) as db:
            current = self._sell_position(db, token, self._manual_access())
            now = self.clock()
            if (
                identity != self.runner.exchange.identity
                or current["version"] != pos["version"]
                or current["qty"] != pos["qty"]
                or current["basis"] != pos["basis"]
                or not quote["quoted_at"] <= now < quote["expires_at"]
            ):
                raise ValueError("持仓或盘口已变化，请重新获取报价")
            db.execute("DELETE FROM manual_sell_quotes WHERE order_hash IS NULL AND expires_at<=?", (now,))
            db.execute(
                """INSERT INTO manual_sell_quotes(quote_id,token,wallet,position_version,expires_at,quote)
                   VALUES(?,?,?,?,?,?)""",
                (
                    quote_id,
                    token,
                    identity,
                    pos["version"],
                    quote["expires_at"],
                    json.dumps(quote, allow_nan=False),
                ),
            )
        return {
            **quote,
            "quote_id": quote_id,
            "title": pos["title"],
            "outcome": pos["outcome"],
            "held_qty": pos["qty"],
        }

    def manual_sell_confirm(self, quote_id):
        if (
            not isinstance(quote_id, str)
            or len(quote_id) != 32
            or any(c not in "0123456789abcdef" for c in quote_id)
        ):
            raise ValueError("无效的卖出报价编号")
        # Manual and automatic actions take locks in the same order. A concurrent settlement
        # or fill cannot update a position between final validation and the durable order.
        with self._step_lock:
            with self.ledger.connection() as db:
                db.execute("BEGIN")
                existing = self.ledger.manual_sell_order(db, quote_id)
                if existing is not None:
                    return existing
                row = db.execute("SELECT * FROM manual_sell_quotes WHERE quote_id=?", (quote_id,)).fetchone()
                if row is None or self.clock() >= row["expires_at"]:
                    raise ValueError("卖出报价已失效，请重新获取报价")
                pos = self._sell_position(db, row["token"], self._manual_access())
                quote = json.loads(row["quote"])
            if (
                row["wallet"] != self.runner.exchange.identity
                or pos["version"] != row["position_version"]
                or pos["qty"] != quote["position_qty"]
                or pos["basis"] != quote["position_basis"]
            ):
                raise ValueError("跟单持仓已变化，请重新获取报价")
            prepared, context = self._manual_quote_call(self.broker.prepare_manual_sell, pos, quote)
            order_hash = prepared.external_id.lower()
            with self.runner._order_lock:
                identity = self._manual_access()
                now = self.clock()
                if (
                    identity != row["wallet"]
                    or now >= min(row["expires_at"], context["expires_at"])
                    or context["action"] != "SELL"
                    or context["token"] != pos["token"]
                    or context["condition"] != pos["cond"]
                    or context["amount_micro"] != quote["qty"]
                    or _units(context["limit"]) < quote["limit_price"]
                    or context["net"] < quote["net"]
                    or context["net"] != context["gross"] - context["fee"]
                ):
                    raise ValueError("报价已变化，重新获取报价后再确认")
                with self.ledger.connection(write=True) as db:
                    current = self._sell_position(db, pos["token"], identity)
                    if (
                        current["version"] != pos["version"]
                        or current["qty"] != pos["qty"]
                        or current["basis"] != pos["basis"]
                        or current.get("peer_qty") != pos.get("peer_qty")
                    ):
                        raise ValueError("跟单持仓已变化，请重新获取报价")
                    context["manual_quote_id"] = quote_id
                    self._insert_order(db, order_hash, "SELL", pos["token"], context, now)
                    claimed = db.execute(
                        "UPDATE manual_sell_quotes SET order_hash=? WHERE quote_id=? AND order_hash IS NULL",
                        (order_hash, quote_id),
                    )
                    if claimed.rowcount != 1:
                        raise ValueError("报价已失效，请重新获取报价")
                    db.execute(
                        "DELETE FROM manual_sell_quotes WHERE token=? AND order_hash IS NULL", (pos["token"],)
                    )
                try:
                    self._submit_recorded(prepared)
                except (ValueError, TypeError, OSError, sqlite3.Error):
                    # The signed hash is durable. A malformed/lost acknowledgement is never a reason to POST again.
                    return {
                        "quote_id": quote_id,
                        "token": pos["token"],
                        "title": pos["title"],
                        "outcome": pos["outcome"],
                        "external_id": order_hash,
                        "state": "SUBMITTING",
                        "message": "委托已记录，等待核对",
                        "qty": 0,
                        "net": 0,
                    }
            with self.ledger.connection() as db:
                return self.ledger.manual_sell_order(db, quote_id)

    def set_enabled(self, enabled, *, expected_revision):
        if type(enabled) is not bool or type(expected_revision) is not int:
            raise ValueError("请刷新页面，重新确认开关状态")
        with self.runner._order_lock:
            with self.ledger.connection() as db:
                control = db.execute("SELECT * FROM control").fetchone()
            if expected_revision != control["revision"]:
                raise ValueError("跟单开关已被更新，请刷新确认")
            if bool(control["enabled"]) == enabled:
                return self.status()
            wallet = control["wallet"]
            if enabled:
                if self.source_wallet == os.getenv("POLYBOT2OTHER_LIVE_FUNDER_ADDRESS", "").strip().lower():
                    raise ValueError("不能跟随当前实盘钱包自身")
                reason = self.runner._access_block(require_wallet=True, require_btc_feed=False)
                if reason:
                    raise ValueError(reason)
                if self._stop.is_set() or self.runner._stop.is_set():
                    raise ValueError("跟单进程正在停止")
                identity = self.runner.exchange.identity
                if not identity or (wallet and wallet != identity):
                    raise ValueError("真实钱包与跟单账本不一致")
                wallet = identity
            now = self.clock()
            with self.ledger.connection(write=True) as db:
                updated = db.execute(
                    """UPDATE control SET enabled=?, revision=revision+1, wallet=?,
                        enabled_at=CASE WHEN ? THEN ? ELSE enabled_at END,last_decision=?,decided_at=?
                        WHERE revision=?""",
                    (
                        int(enabled),
                        wallet,
                        enabled,
                        now,
                        "已开启，等待对方新成交" if enabled else "已关闭，新订单已停止",
                        now,
                        expected_revision,
                    ),
                )
                if updated.rowcount != 1:
                    raise ValueError("跟单开关已被更新，请刷新确认")
                db.execute("UPDATE signals SET state='STOPPED',allocation=0 WHERE state='WAIT'")
        return self.status()

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._since = self.clock()
        self._stop.clear()
        with self.ledger.connection(write=True) as db:
            db.execute("UPDATE signals SET state='STOPPED',allocation=0 WHERE state='WAIT'")
        self._thread = threading.Thread(target=self._loop, name="live-tsamam-copy", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        with self.runner._order_lock:
            pass  # A POST that was already in flight has returned.
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=3)

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.step()
            except Exception as exc:  # noqa: BLE001 -- a vendor SDK exception must not kill recovery.
                with suppress(sqlite3.Error):
                    self._note(f"读取跟单输入或核对订单时出错，正在重试（{type(exc).__name__}）")
            self._stop.wait(1)

    def _note(self, message):
        with self.ledger.connection(write=True) as db:
            self.ledger.note(db, message, self.clock())

    def _funds(self):
        block = self.runner._access_block(require_wallet=True, require_btc_feed=False)
        if block:
            raise ValueError(block)
        with self.runner._lock:
            wallet = dict(self.runner.wallet)
            at = self.runner.open_orders_at
        if wallet.get("stale") or not 0 <= self.clock() - wallet.get("checked_at", 0) <= 25:
            raise ValueError("等待真实钱包余额刷新")
        free = _units(self.runner.available_cash())
        with self.runner._lock:
            if (
                self.runner.wallet.get("checked_at") != wallet["checked_at"]
                or self.runner.open_orders_at != at
            ):
                raise ValueError("钱包余额或挂单已更新，重新核对")
        peer_cash = self.accounts.peer_cash_used(self.source_wallet) if self.accounts else 0
        return live_capital_limits(_units(wallet["balance"]) + peer_cash, self.ledger.realized_pnl()), free

    def step(self):
        with self._step_lock:
            if self._stop.is_set() or self.runner._stop.is_set() or not self.runner.process_lock.locked:
                return
            with self.ledger.connection() as db:
                control = db.execute("SELECT * FROM control").fetchone()
                pending = db.execute(
                    f"SELECT * FROM orders WHERE state IN {PENDING} ORDER BY created_at LIMIT 1"
                ).fetchone()
            if not control["wallet"]:
                return
            if self.runner.exchange.identity != control["wallet"]:
                self._note("真实钱包与跟单账本不一致，等待核对")
                return
            if pending:
                self._reconcile(dict(pending))
                return
            self._settle_one()
            if not control["enabled"]:
                return
            if self.source_wallet == os.getenv("POLYBOT2OTHER_LIVE_FUNDER_ADDRESS", "").strip().lower():
                self._note("当前实盘钱包与跟单账户相同，已停止跟单")
                return
            data = self.leader_reader() or {}
            now = self.clock()
            equity = _source_equity(data, now, self.source_wallet)
            if not equity:
                self._note(f"等待 {self.source_name} 最新成交与资产估值")
                return
            try:
                limits, free = self._funds()
            except ValueError as exc:
                self._note(str(exc))
                return
            with self.ledger.connection(write=True) as db:
                if db.execute("SELECT revision FROM control").fetchone()[0] != control["revision"]:
                    return
                self.ledger.ingest(
                    db, data["recent"], max(self._since, control["enabled_at"]), now, limits, free, equity
                )
                rows = db.execute(
                    "SELECT * FROM signals WHERE state='WAIT' ORDER BY at,seen_ms,rowid"
                ).fetchall()
            batches = {}
            for r in rows:
                batches.setdefault((r["token"], r["side"]), []).append(r)
            for group in batches.values():
                if self._try_order(group, control, data, equity):
                    return

    @staticmethod
    def _budget(db, group, limits, free, equity):
        row = group[-1]
        if row["side"] == "BUY":
            # Wallet cash and the leader's equity can change while waiting for a tradable quote.
            amount = sum(
                min(
                    r["allocation"],
                    proportional_buy(json.loads(r["payload"])["notional"], limits["deploy"], equity),
                )
                for r in group
            )
            capacity = {"cond": row["cond"], "grp": row["grp"], "allocation": limits["deploy"]}
            CopyLiveLedger.cap_buys(db, [capacity], limits, free, exclude_wait_token=row["token"])
            hard_cap = capacity["allocation"]
            prior = db.execute(
                """SELECT 1 FROM orders o JOIN positions p ON p.token=o.token_id
                    WHERE o.action='BUY' AND o.state='FILLED' AND p.cond=? LIMIT 1""",
                (row["cond"],),
            ).fetchone()
            return min(amount, hard_cap), None if prior else hard_cap
        position = db.execute("SELECT qty FROM positions WHERE token=?", (row["token"],)).fetchone()
        return min(sum(r["allocation"] for r in group), position["qty"] if position else 0), None

    def _try_order(self, group, control, data, equity):
        from .copy_live_broker import CopyUnsupported, CopyWait

        latest = group[-1]
        signal = json.loads(latest["payload"])
        signal["price"] = (min if signal["side"] == "BUY" else max)(r["price"] for r in group)
        # Only a new, timely public fill can release accumulated amounts.
        if not 0 <= self.clock() - latest["at"] <= FOLLOW_SECS:
            return False
        limits, free = self._funds()
        with self.ledger.connection() as db:
            amount, first_buy_cap = self._budget(db, group, limits, free, equity)
            if signal["side"] == "SELL":
                signal["peer_qty"] = self._peer_shares(db, latest["token"])
                if signal["peer_qty"] is None:
                    return False
        if not amount:
            return False
        keys = [(r["key"],) for r in group]
        try:
            prepared, context = self.broker.prepare(signal, amount, first_buy_cap_micro=first_buy_cap)
        except CopyWait as exc:
            with self.ledger.connection(write=True) as db:
                if getattr(exc, "dust", False):
                    db.executemany("UPDATE signals SET dust=1 WHERE key=? AND state='WAIT'", keys)
                self.ledger.note(db, str(exc), self.clock())
            return False
        except CopyUnsupported as exc:
            with self.ledger.connection(write=True) as db:
                db.executemany(
                    "UPDATE signals SET state='SKIPPED',allocation=0 WHERE key=? AND state='WAIT'", keys
                )
                self.ledger.note(db, str(exc), self.clock())
            return False
        except Exception as exc:  # noqa: BLE001 -- pre-submit SDK failures are isolated to this market.
            self._note(f"该市场的行情或委托参数暂无法核实（{type(exc).__name__}）")
            return False
        with self.runner._order_lock:
            if self._stop.is_set() or self.runner._stop.is_set():
                return True
            now = self.clock()
            if (
                now - latest["at"] > FOLLOW_SECS
                or not _source_equity(data, now, self.source_wallet)
                or self.runner.exchange.identity != control["wallet"]
                or now >= context["expires_at"]
            ):
                return False
            if self.accounts and self.accounts.peer_pending(self.source_wallet):
                self._note("其他跟单账户有委托待核对，等待确认")
                return True
            limits, free = self._funds()
            with self.ledger.connection(write=True) as db:
                if db.execute("SELECT revision FROM control").fetchone()[0] != control["revision"]:
                    return True
                if db.execute(f"SELECT 1 FROM orders WHERE state IN {PENDING} LIMIT 1").fetchone():
                    return True
                cap = context["amount_micro"]
                new_amount, new_first_cap = self._budget(db, group, limits, free, equity)
                if signal["side"] == "SELL" and signal["peer_qty"] != self._peer_shares(db, latest["token"]):
                    return False
                approved = min(amount, new_amount)
                if context.get("first_buy_uplift") is True and new_amount and new_first_cap and first_buy_cap:
                    approved = min(first_buy_cap, new_first_cap)
                if type(cap) is not int or not 0 < cap <= approved:
                    return False
                order_hash = prepared.external_id.lower()
                self._insert_order(db, order_hash, signal["side"], signal["token"], context, now)
                db.execute(
                    """INSERT OR IGNORE INTO positions(token,cond,grp,slug,title,outcome)
                       VALUES(:token,:cond,:grp,:slug,:title,:outcome)""",
                    signal,
                )
                db.executemany(
                    "UPDATE signals SET state='SUBMITTED',order_hash=? WHERE key=? AND state='WAIT'",
                    ((order_hash, k) for (k,) in keys),
                )
            self._submit_recorded(prepared)
        return True

    def _peer_shares(self, db, token):
        if not self.accounts:
            return 0
        pos = db.execute("SELECT qty FROM positions WHERE token=?", (token,)).fetchone()
        return self.accounts.wallet_sync.peer_shares(self.source_wallet, token, pos["qty"]) if pos else None

    @staticmethod
    def _insert_order(db, order_hash, side, token, context, now):
        db.execute(
            """INSERT INTO orders(external_id,action,token_id,created_at,updated_at,state,amount,limit_price,context)
               VALUES(?,?,?,?,?,'SUBMITTING',?,?,?)""",
            (
                order_hash,
                side,
                token,
                now,
                now,
                context["amount_micro"],
                float(context["limit"]),
                json.dumps(context, allow_nan=False),
            ),
        )

    def _submit_recorded(self, prepared):
        order_hash = prepared.external_id.lower()
        # This intent survives a crash immediately before, during or after POST. Reconciliation alone resolves it.
        try:
            ack = self.broker.submit(prepared)
        except Exception:  # noqa: BLE001 -- after a POST, every transport or SDK failure is ambiguous.
            ack = {}
        if not isinstance(ack, dict) or not isinstance(ack.get("external_id") or "", str):
            ack = {}
        ack_id = ack.get("external_id")
        mismatch = ack.get("identity_mismatch") or (ack_id and ack_id.lower() != order_hash)
        definite = ack.get("rejected") is True and not (
            ack_id or mismatch or response_acceptance_evidence(ack)
        )
        state = "REJECTED" if definite else "PENDING" if ack.get("accepted") and not mismatch else "UNKNOWN"
        message = {
            "REJECTED": ack.get("rejected_reason") or "交易所已确认拒单",
            "PENDING": "订单已提交，等待成交核对",
            "UNKNOWN": "提交结果待核对，暂缓后续跟单",
        }[state]
        with self.ledger.connection(write=True) as db:
            db.execute(
                "UPDATE orders SET state=?,updated_at=?,ack_id=?,submission_json=?,message=? WHERE external_id=?",
                (state, self.clock(), ack_id, json.dumps(ack), message, order_hash),
            )
            self.ledger.note(db, message, self.clock())

    def _reconcile(self, order):
        if order["ack_id"] and order["ack_id"].lower() != order["external_id"]:
            self._note("交易所订单编号与签名不符，需要核对")
            return
        order["strategy_id"] = "TSAMAM_COPY_LIVE"
        result = self.broker.reconcile(order, json.loads(order["context"]))
        if not result.get("terminal"):
            return
        fills = result.get("fills") or []
        # Only aggregate the complete, terminal receipt set, exactly once inside the same transaction.
        receipts = {}
        qty = gross = fee = 0
        for f in fills:
            ident = f["trade_id"]
            if not ident or ident in receipts:
                raise ValueError("重复或缺失成交编号")
            n, cost, charge = _units(f["shares"]), _units(f["notional"]), _units(f["fee"])
            if not n or not cost:
                raise ValueError("待核对链上成交量")
            qty += n
            gross += cost
            fee += charge
            receipts[ident] = (n, cost, charge)
        buy = order["action"] == "BUY"
        if (not qty and not result.get("no_fill")) or (qty and result.get("no_fill")):
            return
        if (gross + fee if buy else qty) > order["amount"] or (not buy and fee > gross):
            self._note("官方成交超出该笔授权额度，等待核对")
            return
        with self.ledger.connection(write=True) as db:
            if not db.execute(
                f"SELECT 1 FROM orders WHERE external_id=? AND state IN {PENDING}", (order["external_id"],)
            ).fetchone():
                return
            db.executemany(
                "INSERT INTO fills(order_hash,trade_id,qty,gross,fee) VALUES(?,?,?,?,?)",
                ((order["external_id"], ident, *amounts) for ident, amounts in receipts.items()),
            )
            if qty and buy:
                db.execute(
                    "UPDATE positions SET qty=qty+?,basis=basis+? WHERE token=?",
                    (qty, gross + fee, order["token_id"]),
                )
            elif qty:
                pos = db.execute(
                    "SELECT qty,basis FROM positions WHERE token=?", (order["token_id"],)
                ).fetchone()
                if not pos or qty > pos["qty"]:
                    raise ValueError("卖出超过跟单持仓，等待核对")
                basis = pos["basis"] * qty // pos["qty"]
                db.execute(
                    "UPDATE positions SET qty=qty-?,basis=basis-?,pnl=pnl+? WHERE token=?",
                    (qty, basis, gross - fee - basis, order["token_id"]),
                )
                if json.loads(order["context"]).get("manual_quote_id"):
                    db.execute(
                        """UPDATE signals SET state='STOPPED',allocation=0 WHERE token=? AND at<=?
                           AND state IN ('WAIT','NEW')""",
                        (order["token_id"], order["created_at"]),
                    )
            message = "已核实实盘成交" if qty else "交易所已确认无成交"
            db.execute(
                "UPDATE orders SET state=?,confirmed_cash=?,updated_at=?,message=? WHERE external_id=?",
                (
                    "FILLED" if qty else "UNFILLED",
                    gross + fee if buy else 0,
                    self.clock(),
                    message,
                    order["external_id"],
                ),
            )
            self.ledger.note(db, message, self.clock())

    def _settle_one(self):
        now = self.clock()
        with self.ledger.connection() as db:
            pos = db.execute(
                "SELECT * FROM positions WHERE qty>0 AND payout IS NULL AND checked_at<? ORDER BY checked_at LIMIT 1",
                (now - 30,),
            ).fetchone()
        if not pos:
            return
        with self.ledger.connection(write=True) as db:
            db.execute("UPDATE positions SET checked_at=? WHERE token=?", (now, pos["token"]))
        if self.accounts and self.accounts.wallet_sync.peer_shares(self.source_wallet, pos["token"], pos["qty"]) is None:
            return
        try:
            payout = self.payout_reader(dict(pos))
        except (OSError, HTTPException, ValueError, TypeError, LookupError, ArithmeticError):
            return  # An unavailable official resolution never changes the live wallet or inventory.
        if type(payout) is not int or not 0 <= payout <= SCALE:
            return
        with self.ledger.connection(write=True) as db:
            if self.accounts:
                # 最后一次交易可能紧贴封盘。只按首次读到官方结果之后最终确认的份额记兑付。
                observed = self._payout_seen.setdefault(pos["token"], self.clock())
                if self.accounts.wallet_sync.checked[1] < observed or self._peer_shares(db, pos["token"]) is None:
                    return
            claim = pos["qty"] * payout // SCALE
            db.execute(
                """UPDATE positions SET pnl=pnl+?-basis,qty=0,basis=0,claim=claim+?,payout=?
                          WHERE token=? AND payout IS NULL AND qty=?""",
                (claim, claim, payout, pos["token"], pos["qty"]),
            )
            db.execute(
                "UPDATE signals SET state='SETTLED',allocation=0 WHERE state='WAIT' AND token=?",
                (pos["token"],),
            )
            self._payout_seen.pop(pos["token"], None)
