"""Independent durable state for authenticated Tsamam copy orders (integer micro-units)."""

import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from .copy_ledger import (
    FOLLOW_SECS,
    MICRO_TTL,
    cap_groups,
    capital_limits,
    distribute,
    proportional_buy,
)
from .copy_market import SCALE

PENDING = "('SUBMITTING','PENDING','UNKNOWN')"
SCHEMA = """
CREATE TABLE IF NOT EXISTS control (
 id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 0,
 enabled_at REAL NOT NULL DEFAULT 0, wallet TEXT, last_decision TEXT NOT NULL DEFAULT '', decided_at REAL NOT NULL DEFAULT 0);
INSERT OR IGNORE INTO control(id) VALUES(1);
CREATE TABLE IF NOT EXISTS signals (
 key TEXT PRIMARY KEY, token TEXT NOT NULL, cond TEXT NOT NULL, grp TEXT NOT NULL, side TEXT NOT NULL,
 at INTEGER NOT NULL, seen_ms INTEGER NOT NULL, price INTEGER NOT NULL, payload TEXT NOT NULL,
 state TEXT NOT NULL, allocation INTEGER NOT NULL DEFAULT 0, dust INTEGER NOT NULL DEFAULT 0, order_hash TEXT);
CREATE INDEX IF NOT EXISTS copy_live_wait ON signals(state, token, side);
CREATE TABLE IF NOT EXISTS orders (
 external_id TEXT PRIMARY KEY, action TEXT NOT NULL, token_id TEXT NOT NULL, created_at REAL NOT NULL,
 updated_at REAL NOT NULL, state TEXT NOT NULL, amount INTEGER NOT NULL, limit_price REAL NOT NULL, context TEXT NOT NULL,
 ack_id TEXT, submission_json TEXT, confirmed_cash INTEGER NOT NULL DEFAULT 0, message TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS copy_live_orders_state ON orders(state, action);
CREATE TABLE IF NOT EXISTS fills (
 order_hash TEXT NOT NULL REFERENCES orders(external_id), trade_id TEXT NOT NULL,
 qty INTEGER NOT NULL, gross INTEGER NOT NULL, fee INTEGER NOT NULL,
 PRIMARY KEY(order_hash,trade_id));
CREATE TABLE IF NOT EXISTS positions (
 token TEXT PRIMARY KEY, cond TEXT NOT NULL, grp TEXT NOT NULL, slug TEXT NOT NULL, title TEXT NOT NULL,
 outcome TEXT NOT NULL, qty INTEGER NOT NULL DEFAULT 0, basis INTEGER NOT NULL DEFAULT 0,
 pnl INTEGER NOT NULL DEFAULT 0, claim INTEGER NOT NULL DEFAULT 0, payout INTEGER, checked_at REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS manual_sell_quotes (
 quote_id TEXT PRIMARY KEY, token TEXT NOT NULL REFERENCES positions(token), wallet TEXT NOT NULL,
 position_version INTEGER NOT NULL, expires_at REAL NOT NULL, quote TEXT NOT NULL,
 order_hash TEXT UNIQUE REFERENCES orders(external_id));
CREATE INDEX IF NOT EXISTS copy_manual_sell_token ON manual_sell_quotes(token);
CREATE TABLE IF NOT EXISTS external_wallet_sales (
 tx TEXT NOT NULL, token TEXT NOT NULL, wallet TEXT NOT NULL, at INTEGER NOT NULL,
 block_number INTEGER NOT NULL, block_hash TEXT NOT NULL, qty INTEGER NOT NULL CHECK(qty>0),
 net INTEGER NOT NULL CHECK(net>0), basis_sold INTEGER, sources TEXT NOT NULL,
 title TEXT NOT NULL, outcome TEXT NOT NULL, PRIMARY KEY(wallet,tx,token));
"""

LIVE_CAPITAL_CEILING = 100 * SCALE


def live_capital_limits(wallet_cash, realized_pnl=0):
    budget_basis = min(wallet_cash, LIVE_CAPITAL_CEILING, max(0, LIVE_CAPITAL_CEILING + realized_pnl))
    return {**capital_limits(budget_basis), "budget_basis": budget_basis}


class CopyLiveLedger:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def connection(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=4)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db

    def status(self):
        with self.connection() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM control").fetchone()
            counts = db.execute(
                f"SELECT count(*), count(CASE WHEN state IN {PENDING} THEN 1 END), "
                "count(CASE WHEN state='FILLED' THEN 1 END) FROM orders"
            ).fetchone()
            totals = db.execute(
                "SELECT coalesce(sum(pnl),0),coalesce(sum(claim),0),coalesce(sum(basis),0) FROM positions"
            ).fetchone()
            markets, groups = {}, {}
            reserved = 0
            for r in db.execute(f"""SELECT p.cond,p.grp,p.basis AS held,coalesce(o.pending,0) AS pending
                        FROM positions p LEFT JOIN (SELECT token_id,sum(amount) AS pending FROM orders
                            WHERE action='BUY' AND state IN {PENDING} GROUP BY token_id) o ON o.token_id=p.token
                        WHERE p.basis>0 OR o.pending>0"""):
                exposure = r["held"] + r["pending"]
                if exposure:
                    markets[r["cond"]] = markets.get(r["cond"], 0) + exposure
                    groups[r["grp"]] = groups.get(r["grp"], 0) + exposure
                reserved += r["pending"]
            positions = [
                dict(r)
                for r in db.execute("SELECT token,cond,title,outcome,qty,basis FROM positions WHERE qty>0")
            ]
            return {
                "orders_enabled": bool(row["enabled"]),
                "revision": row["revision"],
                "enabled_at": row["enabled_at"],
                "last_decision": row["last_decision"],
                "decided_at": row["decided_at"],
                "order_count": counts[0],
                "pending_count": counts[1],
                "filled_count": counts[2],
                "realized_pnl": totals[0],
                "settled_claim_value": totals[1],
                "open_basis": totals[2],
                "positions": positions,
                "last_manual_sell": self.manual_sell_order(db),
                "exposure": {
                    "open_cost": totals[2],
                    "open_buy_reserved": reserved,
                    "markets": markets,
                    "groups": groups,
                },
            }

    @staticmethod
    def manual_sell_order(db, quote_id=None):
        row = db.execute(
            """SELECT q.quote_id,q.token,p.title,p.outcome,o.external_id,o.state,o.message,
                   coalesce((SELECT sum(qty) FROM fills WHERE order_hash=o.external_id),0) AS qty,
                   coalesce((SELECT sum(gross-fee) FROM fills WHERE order_hash=o.external_id),0) AS net
               FROM manual_sell_quotes q JOIN orders o ON o.external_id=q.order_hash
               JOIN positions p ON p.token=q.token
               WHERE (? IS NULL OR q.quote_id=?) ORDER BY o.rowid DESC LIMIT 1""",
            (quote_id, quote_id),
        ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def sell_position(db, token):
        """The last filled order distinguishes holdings that have been sold and acquired again."""
        row = db.execute(
            """SELECT p.*, coalesce((SELECT max(o.rowid) FROM orders o
                                     WHERE o.token_id=p.token AND o.state='FILLED'), 0) AS version
               FROM positions p WHERE p.token=? AND p.qty>0 AND p.payout IS NULL""",
            (token,),
        ).fetchone()
        if row is None:
            raise ValueError("该跟单账户没有这个合约的可卖持仓")
        if db.execute(f"SELECT 1 FROM orders WHERE state IN {PENDING} LIMIT 1").fetchone():
            raise ValueError("有实盘跟单委托待核对，请等成交确认后再操作")
        return dict(row)

    def realized_pnl(self):
        with self.connection() as db:
            return db.execute("SELECT coalesce(sum(pnl),0) FROM positions").fetchone()[0]

    def capital_in_use(self):
        # Attribute open cost and net losses to this follower when estimating another
        # follower's sizing base. Only actual available wallet cash can fund an order.
        with self.connection() as db:
            return db.execute("""SELECT coalesce(sum(basis),0) - min(0,coalesce(sum(pnl),0))
                                 FROM positions""").fetchone()[0]

    def has_pending_order(self):
        with self.connection() as db:
            return db.execute(f"SELECT 1 FROM orders WHERE state IN {PENDING} LIMIT 1").fetchone() is not None

    def recent_history(self, limit=50):
        with self.connection() as db:
            rows = db.execute("""
                SELECT * FROM (
                    SELECT o.updated_at AS at, p.title, p.outcome, o.action,
                           sum(f.qty) AS qty,
                           sum(CASE o.action WHEN 'BUY' THEN f.gross+f.fee ELSE f.gross-f.fee END) AS cash,
                           o.external_id AS id
                    FROM orders o JOIN fills f ON f.order_hash=o.external_id
                    JOIN positions p ON p.token=o.token_id WHERE o.state='FILLED' GROUP BY o.external_id
                    UNION ALL
                    SELECT p.checked_at, p.title, p.outcome, 'SETTLE',
                           (SELECT sum(CASE o.action WHEN 'BUY' THEN f.qty ELSE -f.qty END)
                            FROM orders o JOIN fills f ON f.order_hash=o.external_id WHERE o.token_id=p.token)
                           - (SELECT coalesce(sum(e.qty),0) FROM external_wallet_sales e
                              WHERE e.token=p.token AND e.basis_sold IS NOT NULL),
                           p.claim, p.token FROM positions p WHERE p.payout IS NOT NULL
                ) ORDER BY at DESC, id DESC LIMIT ?
            """, (limit,))
            return [dict(r) for r in rows]

    def wallet_inventory(self, identity):
        with self.connection() as db:
            db.execute("BEGIN")
            control = db.execute("SELECT wallet FROM control").fetchone()[0]
            rows = db.execute("""SELECT p.token,p.cond,p.qty,p.basis,p.title,p.outcome,
                     (SELECT min(created_at) FROM orders WHERE token_id=p.token AND state='FILLED') AS first_at,
                     (SELECT max(updated_at) FROM orders WHERE token_id=p.token AND state='FILLED') AS last_at,
                     (SELECT coalesce(json_extract(context,'$.protocol'),'v1') FROM orders WHERE token_id=p.token
                      AND action='BUY' AND state='FILLED' ORDER BY created_at DESC LIMIT 1) AS protocol
                     FROM positions p WHERE p.qty>0 AND p.payout IS NULL""").fetchall()
            if rows and control != identity:
                raise ValueError("真实钱包与跟单持仓账本不一致")
            return [dict(r) for r in rows]

    def wallet_sales(self, wallet, *, limit=-1):
        with self.connection() as db:
            return [dict(r) for r in db.execute("""SELECT * FROM external_wallet_sales WHERE wallet=?
                    ORDER BY at DESC,tx DESC LIMIT ?""", (wallet, limit))]

    def sale_identifiers(self, token):
        with self.connection() as db:
            rows = db.execute("""SELECT o.external_id,o.updated_at,o.state,f.trade_id FROM orders o
                LEFT JOIN fills f ON f.order_hash=o.external_id WHERE o.token_id=?""", (token,)).fetchall()
        orders = {r["external_id"].lower() for r in rows}
        txs = {r["trade_id"][8:].lower() for r in rows if (r["trade_id"] or "").startswith("polygon:")}
        return orders, txs, max((r["updated_at"] for r in rows if r["state"] == "FILLED"), default=0)

    def record_wallet_sales(self, wallet, sales, sources, position, *, assign):
        # 同一事务保存成交凭证、成本分摊及盈亏。真实现金由交易所读取，此处只记净收入历史。
        with self.connection(write=True) as db:
            for sale in sorted(sales, key=lambda s: (s.at, s.height, s.tx)):
                existing = db.execute("SELECT qty,net,block_hash FROM external_wallet_sales WHERE wallet=? AND tx=? AND token=?",
                                      (wallet, sale.tx, sale.token)).fetchone()
                if existing:
                    if tuple(existing) != (sale.qty, sale.net, sale.block_hash):
                        raise ValueError("同一外部成交回执发生冲突")
                    continue
                basis = None
                if assign:
                    pos = db.execute("SELECT qty,basis FROM positions WHERE token=? AND payout IS NULL",
                                     (sale.token,)).fetchone()
                    if not pos or pos["qty"] < sale.qty:
                        raise ValueError("外部卖出超过当前可归属份额")
                    basis = pos["basis"] * sale.qty // pos["qty"]
                db.execute("""INSERT INTO external_wallet_sales
                    (tx,token,wallet,at,block_number,block_hash,qty,net,basis_sold,sources,title,outcome)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                           (sale.tx, sale.token, wallet, sale.at, sale.height, sale.block_hash, sale.qty,
                            sale.net, basis, json.dumps(sources), position["title"], position["outcome"]))
                if assign:
                    db.execute("UPDATE positions SET qty=qty-?,basis=basis-?,pnl=pnl+? WHERE token=?",
                               (sale.qty, basis, sale.net-basis, sale.token))
                    db.execute("DELETE FROM manual_sell_quotes WHERE token=? AND order_hash IS NULL", (sale.token,))
                    db.execute("""UPDATE signals SET allocation=0,state='STOPPED' WHERE token=? AND side='SELL'
                                  AND at<=? AND state IN ('NEW','WAIT')""", (sale.token, sale.at))

    def reservations(self, read_started_at):
        with self.connection() as db:
            rows = db.execute(
                f"""SELECT external_id,ack_id,CASE WHEN state IN {PENDING} THEN amount ELSE confirmed_cash END cash
                     FROM orders WHERE action='BUY' AND (state IN {PENDING} OR (confirmed_cash>0 AND updated_at>=?))""",
                (read_started_at,),
            ).fetchall()
        return sum(r["cash"] for r in rows) / SCALE, {
            v.lower() for r in rows for v in (r["external_id"], r["ack_id"]) if v
        }

    @staticmethod
    def note(db, text, now):
        db.execute(
            "UPDATE control SET last_decision=?,decided_at=? WHERE last_decision!=?", (text, now, text)
        )

    @staticmethod
    def cap_buys(db, rows, limits, available, *, exclude_wait_token=None):
        by_market, by_group = {}, {}
        basis = 0
        for r in db.execute("SELECT cond,grp,basis FROM positions WHERE basis>0"):
            by_market[r["cond"]] = by_market.get(r["cond"], 0) + r["basis"]
            by_group[r["grp"]] = by_group.get(r["grp"], 0) + r["basis"]
            basis += r["basis"]
        waiting = 0
        for r in db.execute(
            """SELECT cond,grp,allocation FROM signals WHERE state='WAIT' AND side='BUY'
                AND (? IS NULL OR token!=?)""",
            (exclude_wait_token, exclude_wait_token),
        ):
            by_market[r["cond"]] = by_market.get(r["cond"], 0) + r["allocation"]
            by_group[r["grp"]] = by_group.get(r["grp"], 0) + r["allocation"]
            waiting += r["allocation"]
        cap_groups(rows, "cond", by_market, limits["market_cap"])
        cap_groups(rows, "grp", by_group, limits["group_cap"])
        weights = [r["allocation"] for r in rows]
        budget = max(
            0, min(sum(weights), limits["deploy"] - basis - waiting, available - limits["reserve"] - waiting)
        )
        for r, n in zip(rows, distribute(budget, weights)):
            r["allocation"] = n

    def ingest(self, db, recent, boundary, now, limits, available, equity):
        db.execute(
            "UPDATE signals SET state='EXPIRED',allocation=0 WHERE state='WAIT' AND (at<? OR (dust=0 AND at<?))",
            (now - MICRO_TTL, now - FOLLOW_SECS),
        )
        # Keep the collector's activity order, including multiple fills in one transaction.
        for r in recent:
            if (
                r["at"] <= boundary
                or not 0 <= now - r["at"] <= FOLLOW_SECS
                or not boundary * 1000 < r["seen_ms"] <= now * 1000 + 10
            ):
                continue
            if r.get("leader_before") is None or r["side"] not in ("BUY", "SELL"):
                continue
            if not (
                r.get("cond")
                and r.get("grp")
                and r.get("token")
                and r.get("key")
                and type(r.get("notional")) is int
                and r["notional"] > 0
                and type(r.get("size")) is int
                and r["size"] > 0
                and type(r["leader_before"]) is int
                and r["leader_before"] >= 0
            ):
                continue
            args = {**r, "payload": json.dumps(r, allow_nan=False, ensure_ascii=False)}
            added = db.execute(
                """INSERT OR IGNORE INTO signals(key,token,cond,grp,side,at,seen_ms,price,payload,state)
                VALUES(:key,:token,:cond,:grp,:side,:at,:seen_ms,:price,:payload,'NEW')""",
                args,
            ).rowcount
            if not added:
                continue
            if db.execute(
                """SELECT 1 FROM manual_sell_quotes q JOIN orders o ON o.external_id=q.order_hash
                   WHERE q.token=? AND o.state='FILLED' AND o.created_at>=? LIMIT 1""",
                (r["token"], r["at"]),
            ).fetchone():
                db.execute("UPDATE signals SET state='STOPPED' WHERE key=?", (r["key"],))
                continue
            if db.execute(
                "SELECT 1 FROM positions WHERE token=? AND payout IS NOT NULL", (r["token"],)
            ).fetchone():
                db.execute("UPDATE signals SET state='SETTLED' WHERE key=?", (r["key"],))
                continue
            if r["side"] == "BUY":
                amount = proportional_buy(r["notional"], limits["deploy"], equity)
                db.execute("UPDATE signals SET allocation=? WHERE key=?", (amount, r["key"]))
                continue
            # Sell only this strategy's inventory; reduce outstanding buys when the leader cuts exposure.
            before = r["leader_before"]
            sold = min(r["size"], before)
            if before:
                for pending in db.execute(
                    "SELECT key,allocation FROM signals WHERE token=? AND side='BUY' AND state IN ('WAIT','NEW')",
                    (r["token"],),
                ).fetchall():
                    left = pending["allocation"] * (before - sold) // before
                    db.execute(
                        "UPDATE signals SET allocation=?,state=CASE WHEN ?=0 THEN 'SKIPPED' ELSE state END WHERE key=?",
                        (left, left, pending["key"]),
                    )
            pos = db.execute("SELECT qty FROM positions WHERE token=?", (r["token"],)).fetchone()
            pending = db.execute(
                "SELECT coalesce(sum(allocation),0) FROM signals WHERE token=? AND side='SELL' AND state='WAIT'",
                (r["token"],),
            ).fetchone()[0]
            amount = max(0, (pos["qty"] if pos else 0) - pending) * sold // before if before else 0
            db.execute(
                "UPDATE signals SET allocation=?,state=? WHERE key=?",
                (amount, "WAIT" if amount else "SKIPPED", r["key"]),
            )
        buys = [
            dict(r)
            for r in db.execute(
                "SELECT key,cond,grp,allocation FROM signals WHERE side='BUY' AND state='NEW' ORDER BY key"
            )
        ]
        if buys:
            self.cap_buys(db, buys, limits, available)
            db.executemany(
                "UPDATE signals SET allocation=?,state=? WHERE key=?",
                ((r["allocation"], "WAIT" if r["allocation"] else "SKIPPED", r["key"]) for r in buys),
            )
        if recent and buys and not any(r["allocation"] for r in buys):
            self.note(db, "本次买入金额低于可分配精度或额度已满", now)
