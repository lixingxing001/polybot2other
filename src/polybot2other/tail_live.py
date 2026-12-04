"""Reconcile legacy TAIL-R1 holdings using the exit mode recorded at entry."""
from __future__ import annotations

from decimal import Decimal
import time

from .managed_live_store import TAIL_LIVE
from .models import MarketRound
from .tail_ledger import recover_sale
from .tail_market import BOOK_MAX_AGE_MS, SCALE, PublicFeed, units


def fresh(book, now):
    stamp = int(now * 1000)
    return 0 <= stamp - book["received_ms"] <= 4000 and -2000 <= stamp - book["source_ms"] <= BOOK_MAX_AGE_MS


class TailLive:
    def __init__(self, manager, feed=None):
        self.manager = manager
        self.store = manager.store
        self.feed = feed or PublicFeed()
        self.watch = {}
        self.cancel_after = {}
        self.sell_after = {}
        self.heartbeat = 0
        self.message = ""

    def needs_cleanup(self):
        with self.store.lock:
            if self.store.active_orders(TAIL_LIVE) or self.store.positions(TAIL_LIVE, open_only=True):
                return True
            # An order under finalization audit may still acquire a confirmed fill later.
            return self.store.conn.execute(
                "SELECT 1 FROM orders WHERE strategy_id=? AND state='EXPIRED_UNFILLED' LIMIT 1",
                (TAIL_LIVE,),
            ).fetchone() is not None

    def run(self):
        while not self.manager._stop.is_set():
            try:
                if not self.needs_cleanup():
                    return
                self.tick()
            except Exception as exc:
                self.message = str(exc)[:150] if isinstance(exc, ValueError) else f"等待重新核对（{type(exc).__name__}）"
            self.heartbeat = time.time()
            self.manager._stop.wait(8)

    def tick(self):
        if self.manager._stop.is_set() or not self.manager.process_lock.locked:
            self.message = "等待钱包执行进程"
            return
        errors = []
        for order in self.store.active_orders(TAIL_LIVE):
            if order["action"] != "BUY" or time.time() < self.cancel_after.get(order["id"], 0):
                continue
            if not self.manager._access_block():
                self.cancel_after[order["id"]] = time.time() + 30
                try:
                    self.manager.exchange.cancel_passive_buy(order)
                except Exception as exc:
                    errors.append(f"正在重新核对撤单（{type(exc).__name__}）")
        for position in self.store.positions(TAIL_LIVE, open_only=True):
            try:
                self.manage_position(position)
            except Exception as exc:
                errors.append(str(exc)[:100] if isinstance(exc, ValueError) else f"正在重新核对持仓（{type(exc).__name__}）")
        self.message = " · ".join(errors)[:220]

    def manage_position(self, position):
        manager = self.manager
        market = MarketRound(**self.store.market(position["round_id"]))
        if self.store.active_orders(TAIL_LIVE, market.round_id):
            return
        desc = dict(slug=market.slug, token=market.down_token, condition=market.condition_id, condition_id=market.condition_id)
        if time.time() >= market.ends_at:
            result = self.feed.resolution(desc)
            if result:
                self.store.settle_tail(market, result)
            return
        with self.store.lock:
            mode = self.store.conn.execute("SELECT mode FROM tail_live_days WHERE order_id=?", (position["entry_order"],)).fetchone()
            sold = self.store.conn.execute("""SELECT coalesce(sum(confirmed_notional-confirmed_fee),0)
                FROM orders WHERE position_id=? AND action='SELL'""", (position["id"],)).fetchone()[0]
        due = units(position["total_cost"]) - round(sold * SCALE)
        if not mode or mode[0] != "recover" or due <= 0 or manager._access_block():
            return
        if time.time() < self.sell_after.get(position["id"], 0):
            return
        info = manager.exchange.market_info(market, force=True)
        book = self.feed.book(desc, live_info=info)
        total = units(position["remaining_shares"])
        if not fresh(book, time.time()) or book["tick"] != units(info["tick_size"]):
            self.watch.pop(position["id"], None)
            return
        if info["fee_exponent"] != int(info["fee_exponent"]):
            raise ValueError("未知费率精度，等待官方确认")
        sale = recover_sale(book, total, due, (Decimal(str(info["fee_rate"])), int(info["fee_exponent"])),
                            original_quantity=units(position["initial_shares"]), original_cost=units(position["total_cost"]))
        if not sale or sale["qty"] >= total:
            self.watch.pop(position["id"], None)
            return
        prior = self.watch.get(position["id"])
        if not prior or book["received_ms"] - prior[0] > 90_000:
            self.watch[position["id"]] = (book["received_ms"], book["source_ms"])
            return
        if book["source_ms"] <= prior[1] or book["received_ms"] < prior[0] + 1000:
            return
        with manager._order_lock:
            if (manager._stop.is_set() or manager._access_block() or self.store.active_orders(TAIL_LIVE, market.round_id)
                    or position != self.store.position(position["id"]) or time.time() >= market.ends_at):
                return
            token = manager.exchange.token_balance(position["token_id"])
            qty = sale["qty"] / SCALE
            if min(token["balance"], token["allowance"]) < qty:
                raise ValueError("本策略持仓的真实份额或授权不足")
            limit = sale["legs"][-1][0] / SCALE
            signed = manager.exchange.prepare(market, market.down_token, "SELL", qty, limit, info)
            if not fresh(book, time.time()) or manager._stop.is_set() or time.time() >= market.ends_at or manager._access_block():
                return
            order = self.store.prepare_order(signed.external_id, TAIL_LIVE, market, market.down_token,
                "No", "SELL", limit, shares=qty, position_id=position["id"], reason="净价翻倍，按实际回款收回本金")
            self.sell_after[position["id"]] = time.time() + 30
            self.watch.pop(position["id"], None)
            manager._submit(order, signed)
