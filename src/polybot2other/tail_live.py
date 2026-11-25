"""TAIL-R1 uses the shared wallet coordinator but its own daily signal and exit election."""
from __future__ import annotations

from decimal import Decimal
import time

from .managed_live_store import TAIL_LIVE, finite
from .models import MarketRound
from .tail_ledger import recover_sale
from .tail_market import BOOK_MAX_AGE_MS, DECISION_WINDOW, EXPOSURE_CAP, ORDER_LIFE, SCALE, PublicFeed, next_period, units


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

    def settings(self):
        with self.store.lock:
            row = dict(self.store.conn.execute("SELECT * FROM tail_live_config WHERE id=1").fetchone())
        row["enabled"] = bool(row["enabled"])
        return row

    def entry_block(self):
        return self.manager._access_block(require_wallet=True, require_btc_feed=False)

    def configure(self, payload):
        if not isinstance(payload, dict) or set(payload) != {"enabled", "budget", "mode", "revision"}:
            raise ValueError("请同时提交开关、每期金额、退出方式和设置版本")
        enabled, mode = payload["enabled"], payload["mode"]
        if type(enabled) is not bool or mode not in ("hold", "recover") or type(payload["revision"]) is not int:
            raise ValueError("尾部实盘设置无效")
        budget = finite(payload["budget"], 1, EXPOSURE_CAP / SCALE)
        if round(budget, 2) != budget:
            raise ValueError("每期金额最多保留两位小数")
        with self.manager._order_lock, self.store.lock, self.store.conn:
            current = self.settings()
            if payload["revision"] != current["revision"]:
                raise ValueError("设置已在其他窗口更新，请重新读取")
            if enabled:
                if not self.store.config()["enabled"]:
                    raise ValueError("请先确认 BTC 页的共享实盘总开关已开启")
                block = self.entry_block()
                if block:
                    raise ValueError(block)
            armed = time.time() if enabled and not current["enabled"] else current["armed_at"]
            self.store.conn.execute("""UPDATE tail_live_config SET enabled=?, mode=?, budget=?,
                armed_at=?,revision=revision+1 WHERE id=1""", (enabled, mode, budget, armed))
            if not enabled:
                self.store.request_tail_cancels()
        return self.snapshot()

    def exposure(self):
        with self.store.lock:
            held = sum(p["remaining_cost"] for p in self.store.positions(TAIL_LIVE, open_only=True))
            reserved = sum(max(0, o["requested_cash"] - o["confirmed_notional"] - o["confirmed_fee"])
                           for o in self.store.active_orders(TAIL_LIVE) if o["action"] == "BUY")
        return round(held + reserved, 6)

    def snapshot(self):
        with self.store.lock:
            settings = self.settings()
            master = self.store.config()["enabled"]
            history = [dict(row) for row in self.store.conn.execute("""
                SELECT d.day,d.mode,d.at,d.reason,d.expires,o.state,o.limit_price,o.confirmed_shares,
                    o.confirmed_notional,o.confirmed_fee,o.error FROM tail_live_days d
                LEFT JOIN orders o ON o.id=d.order_id ORDER BY d.day DESC LIMIT 30""")]
            positions = [dict(row) for row in self.store.conn.execute("""
                SELECT p.round_id,p.status,p.remaining_shares,p.total_cost,p.claim_due,p.realized_pnl,d.mode,
                    (SELECT round(coalesce(sum(confirmed_notional-confirmed_fee),0),6) FROM orders s
                     WHERE s.position_id=p.id AND s.action='SELL') AS recovered
                FROM positions p JOIN tail_live_days d ON d.order_id=p.entry_order
                ORDER BY p.id DESC LIMIT 30""")]
            exposure = self.exposure()
        wallet = self.manager.wallet
        capacity = None
        if wallet.get("ready"):
            capacity = max(0, min(self.manager.available_cash(), wallet.get("allowance") or 0,
                                  EXPOSURE_CAP / SCALE - exposure))
        period = next_period(time.time())
        if settings["armed_at"] > period["cut"] or (history and history[0]["day"] == period["day"]):
            period = next_period(period["cut"] + DECISION_WINDOW)
        return {"strategy": TAIL_LIVE, "settings": settings, "master": master, "exposure": exposure, "capacity": capacity,
                "cap": EXPOSURE_CAP / SCALE, "balance": wallet.get("balance") if wallet.get("ready") else None,
                "blocked": self.entry_block(), "heartbeat": self.heartbeat,
                "message": self.message, "next_cut": period["cut"],
                "days": history, "positions": positions}

    def run(self):
        while not self.manager._stop.is_set():
            try:
                self.tick()
            except Exception as exc:
                self.message = str(exc)[:150] if isinstance(exc, ValueError) else f"等待重新核对（{type(exc).__name__}）"
            self.heartbeat = time.time()
            self.manager._stop.wait(8)

    def tick(self):
        if self.manager._stop.is_set() or not self.manager.process_lock.locked:
            self.message = "等待钱包执行进程"
            return
        cfg = self.settings()
        master = self.store.config()["enabled"]
        errors = []
        for order in self.store.active_orders(TAIL_LIVE):
            if order["action"] != "BUY":
                continue
            with self.store.lock:
                item = self.store.conn.execute("""SELECT expires, EXISTS(SELECT 1 FROM tail_cancel_requests
                    WHERE order_id=?) AS cancel FROM tail_live_days WHERE order_id=?""", (order["id"], order["id"])).fetchone()
            if item and (item["cancel"] or not master or not cfg["enabled"] or time.time() >= item["expires"]):
                if time.time() >= self.cancel_after.get(order["id"], 0) and not self.manager._access_block():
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
        now = time.time()
        p = next_period(now)
        with self.store.lock, self.store.conn:
            due = (now - DECISION_WINDOW,)
            self.store.conn.execute("""INSERT OR IGNORE INTO tail_live_days(day,at,mode,reason)
                SELECT day,cut+?,mode,'判断窗口已结束，未提交订单。' || last_detail
                FROM tail_live_checks WHERE cut<=?""", (DECISION_WINDOW, *due))
            self.store.conn.execute("DELETE FROM tail_live_checks WHERE cut<=?", due)
        try:
            self.check_entry(cfg, master, now, p)
        finally:
            if errors:
                self.message = " · ".join([self.message, *errors])[:220]

    def check_entry(self, cfg, master, now, p):
        if not master or not cfg["enabled"]:
            self.message = "新开仓已关闭"
            return
        if cfg["armed_at"] > p["cut"]:
            self.message = "已错过本期判断，等待下一期"
            return
        if now < p["cut"]:
            self.message = "已准备，等待本期正式判断"
            return
        with self.store.lock:
            seen = self.store.conn.execute("SELECT 1 FROM tail_live_days WHERE day=?", (p["day"],)).fetchone()
        if seen:
            self.message = "本期判断已记录"
            return
        self.note_check(p, cfg, "等待正式行情和钱包复核")
        block = self.entry_block()
        if block:
            self.message = block
            self.note_check(p, cfg, block)
            return
        try:
            view = self.feed.scan(p, int(now))
            if (not view["formal"] or view["day"] != p["day"] or view["history_end"] != p["cut"]
                    or view["spot_at"] != p["cut"] or not p["cut"] <= view["at"] < p["cut"] + DECISION_WINDOW):
                raise ValueError("当期正式行情资料未就绪")
            if view["reason"]:
                self.skip(p, cfg, view["reason"])
            else:
                self.enter(p, cfg, view["chosen"])
        except Exception as exc:
            self.note_check(p, cfg, str(exc)[:100] if isinstance(exc, ValueError) else "行情或钱包读取暂不可用")
            raise

    def note_check(self, p, cfg, detail):
        with self.store.lock, self.store.conn:
            self.store.conn.execute("INSERT OR REPLACE INTO tail_live_checks VALUES(?,?,?,?)",
                                    (p["day"], p["cut"], cfg["mode"], detail))

    def skip(self, p, cfg, reason):
        with self.manager._order_lock, self.store.lock, self.store.conn:
            now = time.time()
            if (self.settings()["revision"] == cfg["revision"] and self.store.config()["enabled"]
                    and p["cut"] <= now < p["cut"] + DECISION_WINDOW):
                self.store.conn.execute("INSERT OR IGNORE INTO tail_live_days VALUES(?,?,?,?,NULL,NULL)",
                                        (p["day"], now, cfg["mode"], reason))
        self.message = reason

    def enter(self, p, cfg, chosen):
        tokens = self.feed.live_tokens(p, chosen)
        if tokens["No"] != chosen["token"]:
            raise ValueError("正式判断和可交易代币不匹配")
        market = MarketRound(chosen["slug"], "BTC", p["cut"], p["end"], chosen["strike"],
                             condition_id=chosen["condition"], up_token=tokens["Yes"], down_token=tokens["No"],
                             slug=chosen["slug"], event_slug=p["event"])
        info = self.manager.exchange.market_info(market, force=True)
        if info["fee_rate"] and info.get("taker_only") is not True:
            raise ValueError("尚未确认本市场挂单零手续费")
        book = self.feed.book(chosen, live_info=info)
        if not book["bids"] or not book["asks"] or not fresh(book, time.time()):
            raise ValueError("等待可信的双边盘口")
        px = book["bids"][0][0]
        if not 30_000 <= px <= 70_000 or chosen["probability"] + 1e-12 < px / SCALE + .03:
            self.skip(p, cfg, "可挂买价超出 3～7 美分或当前优势不足 3 个百分点")
            return
        if book["tick"] != units(info["tick_size"]) or px % book["tick"]:
            raise ValueError("官方挂单精度待核对")
        quantity = (units(cfg["budget"]) * SCALE // px) // 10_000 * 10_000
        if quantity < book["minimum"]:
            self.skip(p, cfg, "每期金额不足官方最小挂单份额")
            return
        with self.manager._order_lock:
            now = time.time()
            if (self.manager._stop.is_set() or cfg != self.settings() or not self.store.config()["enabled"]
                    or not p["cut"] <= now < p["cut"] + DECISION_WINDOW):
                return
            block = self.entry_block()
            if block:
                raise ValueError(block)
            if (self.manager.available_cash() < cfg["budget"] or (self.manager.wallet.get("allowance") or 0) < cfg["budget"]
                    or self.exposure() + cfg["budget"] > EXPOSURE_CAP / SCALE):
                self.skip(p, cfg, "可用余额、钱包授权或本策略的同时投入额度不足")
                return
            expires = int(now) + ORDER_LIFE
            signed = self.manager.exchange.prepare_passive_buy(market, quantity / SCALE, px / SCALE, expires, cfg["budget"], info)
            now = time.time()
            if (not fresh(book, now) or now >= p["cut"] + DECISION_WINDOW or self.manager._stop.is_set()
                    or self.entry_block()):
                raise ValueError("签名前后行情或钱包状态变化，重新判断")
            self.store.save_market(market)
            order = self.store.prepare_order(signed.external_id, TAIL_LIVE, market, tokens["No"], "No", "BUY",
                px / SCALE, cash=cfg["budget"], shares=quantity / SCALE, now=now,
                reason=f"目标 ${chosen['strike']:,}，历史频率 {chosen['probability']:.1%}，限价 {px / SCALE:.1%}",
                tail_entry={"day": p["day"], "mode": cfg["mode"], "revision": cfg["revision"], "expires": expires})
            self.manager._submit(order, signed)
            self.message = "本期已提交限价挂单，等待官方核对"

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
