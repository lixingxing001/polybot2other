"""Independent live copy accounts sharing one wallet and its execution lock."""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit

from .copy_live import mark_positions, read_leader, register_paper_account, snapshot
from .copy_live_worker import CopyLiveWorker
from .copy_market import GAMMA, WALLET, address, public_json
from .copy_wallet_sync import CopyWalletSync


def resolve_account(reference):
    if not isinstance(reference, str) or not 0 < len(reference.strip()) <= 300:
        raise ValueError("请输入 Polymarket 用户名、主页链接或钱包地址")
    value = reference.strip()
    if "://" in value:
        url = urlsplit(value)
        if url.scheme not in ("https", "http") or url.netloc.lower() not in ("polymarket.com", "www.polymarket.com"):
            raise ValueError("请使用 Polymarket 个人主页链接")
        match = re.fullmatch(r"/(?:[a-z]{2}(?:-[A-Za-z]{2})?/)?(@[^/]+|profile/[^/]+)/?", unquote(url.path))
        if not match:
            raise ValueError("请输入个人主页链接或钱包地址")
        value = match[1].removeprefix("profile/")
    raw_address = value.lower().startswith("0x") and not value.startswith("@")
    if raw_address:
        wallet = address(value)
        try:
            profile = public_json(GAMMA + "/public-profile", {"address": wallet})
        except HTTPError as exc:
            if exc.code != 404:
                raise
            profile = None
        if profile and address(profile.get("proxyWallet")) != wallet:
            raise ValueError("官方主页返回的钱包地址不匹配")
    else:
        handle = value.removeprefix("@")
        if not handle or len(handle) > 100 or any(c.isspace() or c in "/?#@" for c in handle):
            raise ValueError("用户名格式无效，也可以使用 0x 开头的钱包地址")
        rows = public_json(GAMMA + "/public-search", {"q": handle, "search_profiles": "true", "limit_per_type": 25})
        matches = {address(p["proxyWallet"]): p for p in rows.get("profiles") or []
                   if p.get("proxyWallet") and handle.casefold() in
                   {str(p.get(k) or "").casefold() for k in ("name", "pseudonym")}}
        if len(matches) != 1:
            raise ValueError("未找到唯一匹配的用户，请粘贴该账户的 0x 钱包地址")
        wallet, profile = next(iter(matches.items()))
    name = (profile or {}).get("name") or (profile or {}).get("pseudonym") or (wallet[:8] + "…" + wallet[-4:])
    return wallet, str(name)[:100]


@dataclass
class FollowedAccount:
    wallet: str
    name: str
    worker: CopyLiveWorker


def register_source(reference):
    try:
        wallet, name = resolve_account(reference)
    except (OSError, HTTPException, LookupError) as exc:
        raise RuntimeError("暂时读不到 Polymarket 公开账户，请稍后重试") from exc
    if wallet == os.getenv("POLYBOT2OTHER_LIVE_FUNDER_ADDRESS", "").strip().lower():
        raise ValueError("不能跟随当前实盘钱包自身")
    register_paper_account(wallet, name)
    return wallet, name


class CopyAccounts:
    def __init__(self, runner):
        self.runner = runner
        self.lock = threading.RLock()
        self.running = False
        self.wallet_sync = CopyWalletSync(self)
        primary = CopyLiveWorker(runner, read_leader, accounts=self)
        self.primary = primary.ledger
        self.members = {WALLET: FollowedAccount(WALLET, "Tsamam", primary)}
        with self.primary.connection(write=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS followed_accounts (wallet TEXT PRIMARY KEY, name TEXT NOT NULL)")
            rows = db.execute("SELECT wallet,name FROM followed_accounts ORDER BY rowid").fetchall()
        for row in rows:
            wallet = address(row["wallet"])
            self.members[wallet] = self._new_member(wallet, row["name"])

    def _new_member(self, wallet, name):
        base = Path(self.runner.path) / "copy-leaders" / wallet
        base.mkdir(parents=True, exist_ok=True)
        worker = CopyLiveWorker(self.runner, lambda: read_leader(wallet=wallet), path=base / "live.sqlite3",
                                source_name=name, source_wallet=wallet, accounts=self)
        return FollowedAccount(wallet, name, worker)

    def all(self):
        with self.lock:
            return tuple(self.members.values())

    def sync_members(self):
        # The public collector also accepts additions when the live service is offline.
        entries = read_leader("/api/accounts").get("accounts")
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict) and isinstance(entry.get("leader_name"), str):
                    try:
                        wallet = address(entry.get("leader"))
                    except ValueError:
                        continue
                    self.remember(wallet, entry["leader_name"])

    def member(self, wallet):
        wallet = address(wallet)
        with self.lock:
            member = self.members.get(wallet)
        if member is None:
            self.sync_members()
            with self.lock:
                member = self.members.get(wallet)
        if member is None:
            raise ValueError("该跟单账户尚未添加")
        return member

    def add(self, reference):
        return self.remember(*register_source(reference))

    def remember(self, wallet, name):
        with self.lock:
            if wallet in self.members:
                return self.members[wallet]
            member = self._new_member(wallet, name)
            with self.primary.connection(write=True) as db:
                db.execute("INSERT INTO followed_accounts(wallet,name) VALUES(?,?)", (wallet, name))
            self.members[wallet] = member
            if self.running:
                member.worker.start()
            return member

    def start(self):
        self.sync_members()
        with self.lock:
            if self.running:
                return
            self.running = True
            self.wallet_sync.start()
            for member in self.members.values():
                member.worker.start()

    def stop(self):
        with self.lock:
            self.running = False
            members = tuple(self.members.values())
        for m in members:
            m.worker.stop()
        self.wallet_sync.stop()

    def reservations(self, read_started_at):
        total, orders = 0, set()
        for member in self.all():
            reserved, ids = member.worker.reservations(read_started_at)
            total += reserved
            orders.update(ids)
        return round(total, 6), orders

    def peer_cash_used(self, wallet):
        return sum(m.worker.ledger.capital_in_use() for m in self.all() if m.wallet != wallet)

    def peer_pending(self, wallet):
        return any(m.worker.ledger.has_pending_order() for m in self.all() if m.wallet != wallet)

    def view(self, selected, *, quotes=True):
        positions, history, accounts, sales = [], [], [], []
        members = self.all()
        for member in members:
            ledger = member.worker.ledger
            state = member.worker.status()
            label = {"leader": member.wallet, "leader_name": member.name}
            accounts.append({**label, "enabled": state["orders_enabled"]})
            if state["last_manual_sell"]:
                sales.append({**state["last_manual_sell"], **label})
            for position in state["positions"]:
                position.update(label)
                positions.append(position)
            history.extend({**row, **label} for row in ledger.recent_history())
            if member.wallet == selected.wallet:
                execution = state
        positions, reviews = self.wallet_sync.project(positions)
        execution["positions"] = [p for p in positions if p["leader"] == selected.wallet]
        execution["positions_pending"] = any(selected.wallet in r["leaders"] for r in reviews)
        history.extend(self.wallet_sync.sale_history(members))
        if quotes and positions:
            mark_positions(self.runner.exchange, positions)
        execution["block_reason"] = self.runner._access_block(require_wallet=True, require_btc_feed=False)
        leader = read_leader("/api/status", wallet=selected.wallet)
        view = snapshot(self.runner, leader, time.time(), execution=execution, source_wallet=selected.wallet,
                        source_name=selected.name, peer_cash_used=self.peer_cash_used(selected.wallet))
        history.sort(key=lambda r: (r["at"], r["id"], r["leader"]), reverse=True)
        return {**view, "mode": "LIVE_COPY", "leader": selected.wallet, "leader_name": selected.name,
                "accounts": accounts, "all_positions": positions, "all_history": history[:50],
                "position_reviews": reviews,
                "manual_sales": sales,
                "pending_anywhere": self.peer_pending(selected.wallet) or bool(execution["pending_count"]),
                "orders_enabled": execution["orders_enabled"], "revision": execution["revision"],
                "execution": execution, "control_token": self.runner.control_token}
