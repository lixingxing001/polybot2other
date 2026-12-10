"""同一个实盘钱包只核对一次，多来源份额出现差额时保留归属待核对。"""

import json
import logging
import os
import threading
import time
from collections import defaultdict
from contextlib import ExitStack
from dataclasses import dataclass

from .copy_market import address
from .copy_wallet_chain import BLOCK_TTL, READ_ERRORS, read_balances, read_sales

LOG = logging.getLogger(__name__)
# 后台轮询，页面请求只读最近一次结果；每个代币只读取一份钱包余额。
SYNC_INTERVAL = 30
# 余额没变也按两分钟核对钱包活动，重读最近一小时以覆盖官方索引延迟。
ACTIVITY_INTERVAL = 120
ACTIVITY_OVERLAP = 3600


@dataclass(frozen=True)
class HoldingCheck:
    qty: int
    owners: dict
    reason: str


class CopyWalletSync:
    def __init__(self, accounts):
        self.accounts = accounts
        self._stop = threading.Event()
        self._thread = None
        self.checked = (None, 0, {})
        self._last_error = None
        self._scan_identity = None
        self._scanned = {}
        self._retry = set()

    def start(self):
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="copy-wallet-reconcile", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)

    def _run(self):
        while not self._stop.is_set():
            try:
                self.refresh()
                self._last_error = None
            except Exception as exc:  # 供应商异常不包含在日志中，失败不能更新账本或标为零持仓。
                self.checked = (None, 0, {})
                if type(exc) != self._last_error:
                    LOG.warning("实盘跟单钱包份额待核对 error=%s", type(exc).__name__)
                    self._last_error = type(exc)
            self._stop.wait(SYNC_INTERVAL)

    @staticmethod
    def _inventory(members, identity):
        grouped = defaultdict(dict)
        for member in members:
            for row in member.worker.ledger.wallet_inventory(identity):
                grouped[row["token"]][member.wallet] = row
        return grouped

    def refresh(self):
        runner = self.accounts.runner
        identity = runner.exchange.identity
        wallet = address(os.getenv("POLYBOT2OTHER_LIVE_FUNDER_ADDRESS"))
        if identity != self._scan_identity:
            self._scanned.clear()
            self._retry.clear()
            self._scan_identity = identity
        members = self.accounts.all()
        inventory = self._inventory(members, identity)
        if not inventory:
            self.checked = (identity, time.time(), {})
            return
        ledgers = {m.wallet: m.worker.ledger for m in members}
        history = [r for ledger in ledgers.values() for r in ledger.wallet_sales(wallet)]
        pending_qty = defaultdict(int)
        for row in history:
            if row["basis_sold"] is None:
                pending_qty[row["token"]] += row["qty"]
        markets = {}
        for token, owners in inventory.items():
            options = {(p["cond"], p["protocol"]) for p in owners.values()}
            if len(options) == 1 and all(p["first_at"] and p["last_at"] for p in owners.values()):
                market, protocol = options.pop()
                if protocol in ("v1", "v2"):
                    markets[token] = (market, protocol)
        block = read_balances(wallet, {t: m[1] for t, m in markets.items()})
        if set(markets) != block.balances.keys():
            raise ValueError("钱包余额响应与本次核对的份额清单不一致")
        checks, starts = {}, {}
        for token, qty in block.balances.items():
            owners = inventory[token]
            quantities = {k: p["qty"] for k, p in owners.items()}
            deficit = sum(quantities.values()) - qty
            reason = ""
            if any(p["last_at"] >= block.at for p in owners.values()):
                reason = "等待成交所在区块最终确认"
            else:
                if deficit > 0:
                    reason = "钱包份额与跟单账本的差额待核对"
                if pending_qty[token]:
                    reason = "外部卖出的账户归属待核对"
                if token in self._retry:
                    reason = "等待核实外部卖出的链上回执"
                scanned = self._scanned.get(token, 0)
                unexplained = deficit > pending_qty[token]
                if unexplained or token in self._retry or block.at-scanned >= ACTIVITY_INTERVAL:
                    first = int(min(p["first_at"] for p in owners.values()))
                    starts[token] = first if unexplained else max(first, scanned-ACTIVITY_OVERLAP)
                    if not scanned and not reason:
                        reason = "正在核对钱包成交记录"
            checks[token] = HoldingCheck(qty, quantities, reason)
        if not starts or self._stop.is_set():
            self.checked = (identity, block.at, checks)
            return

        # 先发布份额差额，再查询成交凭证；查历史活动失败也不能恢复旧份额的卖出按钮。
        self.checked = (identity, block.at, checks)
        known = {r["tx"] for r in history}
        order_ids, last_fill = {}, {}
        for token in starts:
            order_ids[token], last_fill[token] = set(), 0
            for ledger in ledgers.values():
                orders, txs, at = ledger.sale_identifiers(token)
                order_ids[token].update(orders)
                known.update(txs)
                last_fill[token] = max(last_fill[token], at)
        try:
            evidence, incomplete = read_sales(wallet, {t: markets[t] for t in starts}, block, starts, known)
        except READ_ERRORS:
            return
        with ExitStack() as locks:
            # 网络请求在锁外。写入前按执行器相同顺序锁定，重读所有来源，避免成交并发或重启重复补记。
            for m in members:
                locks.enter_context(m.worker._step_lock)
            locks.enter_context(runner._order_lock)
            if (self._stop.is_set() or runner._stop.is_set() or not runner.process_lock.locked
                    or runner.exchange.identity != identity or tuple(self.accounts.all()) != members
                    or any(l.has_pending_order() for l in ledgers.values())
                    or self._inventory(members, identity) != inventory
                    or time.time() - block.at > BLOCK_TTL):
                return
            for token in starts:
                owners = inventory[token]
                current = checks[token]
                deficit = sum(current.owners.values()) - current.qty - pending_qty[token]
                reason = "钱包份额与跟单账本的差额待核对" if deficit > 0 else ""
                if pending_qty[token]:
                    reason = "外部卖出的账户归属待核对"
                if token in incomplete:
                    self._retry.add(token)
                    reason = "等待核实外部卖出的链上回执"
                else:
                    self._retry.discard(token)
                first_at = min(p["first_at"] for p in owners.values())
                sales = [s for s in evidence.get(token, [])
                         if s.at >= first_at and not s.order_hashes.intersection(order_ids[token])]
                if sales:
                    sold = sum(s.qty for s in sales)
                    # 同期额外买入、转账或其它账户成交都可能抵消卖出。只在差额完全对上时结转成本。
                    assign = (len(owners) == 1 and sold == deficit and not pending_qty[token]
                              and token not in incomplete and last_fill[token] < min(s.at for s in sales))
                    source = next(iter(owners))
                    target = ledgers[source] if assign else self.accounts.primary
                    target.record_wallet_sales(wallet, sales, sorted(owners), owners[source], assign=assign)
                    reason = "" if assign else "外部卖出的账户归属待核对"
                    LOG.info("跟单钱包外部卖出已记录 token=%s count=%s qty=%s net=%s assigned=%s",
                             token, len(sales), sold, sum(s.net for s in sales), assign)
                    if assign:
                        current = HoldingCheck(current.qty, {source: current.qty}, reason)
                checks = {**checks, token: HoldingCheck(current.qty, current.owners, reason)}
                if token not in incomplete:
                    self._scanned[token] = block.at
            self.checked = (identity, block.at, checks)

    def _current(self):
        identity, at, checks = self.checked
        if not identity or not -5 <= time.time() - at <= BLOCK_TTL:
            return {}
        try:
            return checks if identity == self.accounts.runner.exchange.identity else {}
        except ValueError:
            return {}

    def peer_shares(self, leader, token, qty):
        """返回其它跟单账户保留的微份额；归属待核对时不接受卖出或按旧份额结算。"""
        check = self._current().get(token)
        if check and not check.reason and check.owners.get(leader) == qty:
            return sum(check.owners.values()) - qty
        return None

    def project(self, positions):
        checks = self._current()
        grouped = defaultdict(list)
        for p in positions:
            grouped[p["token"]].append(p)
        confirmed, reviews = [], []
        for token, rows in grouped.items():
            check = checks.get(token)
            owners = {p["leader"]: p["qty"] for p in rows}
            matches = bool(check and owners == check.owners)
            if matches and not check.reason:
                confirmed.extend(rows)
                continue
            first = rows[0]
            reviews.append({"token": token, "title": first["title"], "outcome": first["outcome"],
                            "leaders": list(owners), "leader_names": [p["leader_name"] for p in rows],
                            "wallet_qty": check.qty if matches else None, "ledger_qty": sum(owners.values()),
                            "reason": check.reason if matches else "等待核实钱包实际份额"})
        return confirmed, reviews

    @staticmethod
    def sale_history(members):
        wallet = os.getenv("POLYBOT2OTHER_LIVE_FUNDER_ADDRESS", "").strip().lower()
        names = {m.wallet: m.name for m in members}
        result = []
        for member in members:
            for r in member.worker.ledger.wallet_sales(wallet, limit=50):
                assigned = r["basis_sold"] is not None
                sources = json.loads(r["sources"])
                label = names.get(sources[0], sources[0]) if assigned else "归属待核对"
                result.append({"at": r["at"], "title": r["title"], "outcome": r["outcome"], "qty": r["qty"],
                               "cash": r["net"], "action": "EXTERNAL_SELL", "tx": r["tx"], "id": r["tx"],
                               "leader": sources[0] if assigned else "", "leader_name": label,
                               "sources": sources, "basis_sold": r["basis_sold"]})
        return result
