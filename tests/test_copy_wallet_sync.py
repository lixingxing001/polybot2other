import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest
from eth_abi import encode

from polybot2other import copy_wallet_chain as chain, copy_wallet_sync as sync
from polybot2other.copy_accounts import CopyAccounts
from polybot2other.copy_market import SCALE, WALLET
from test_copy_live_worker import Rig

FUNDER = "0x" + "34" * 20
OTHER = "0x" + "53" * 20
TX = "0x" + "51" * 32
BH = "0x" + "52" * 32
ORDER = "0x" + "42" * 32
COND = "0x" + "82" * 32
TOKEN = "722"
OWNER = "0x" + FUNDER[2:].zfill(64)
ZERO = "0x" + "0" * 64


def test_wallet_balance_batch_checks_both_protocols_and_rejects_missing_response(monkeypatch):
    queries = []
    def rpc(url, method, params):
        if method == "eth_chainId":
            return "0x89"
        if method == "eth_getBlockByNumber":
            return {"hash": BH, "number": "0x14", "timestamp": hex(int(time.time()))}
        call, height = params
        assert height == "0x14" and call["data"].startswith("0x4e1273f4")
        queries.append(call["to"])
        qty = 2500 if call["to"] == chain.CONTRACTS["v1"] else 7000
        return "0x" + encode(["uint256[]"], [[qty]]).hex()
    monkeypatch.setattr(chain, "rpc", rpc)
    block = chain.read_balances(FUNDER, {TOKEN: "v2", "81": "v1"})
    assert block.balances == {TOKEN: 7000, "81": 2500}
    assert set(queries) == set(chain.CONTRACTS.values())
    monkeypatch.setattr(chain, "rpc", lambda u, m, p: "0x" if m == "eth_call" else rpc(u, m, p))
    with pytest.raises(ValueError, match="暂未取得"):
        chain.read_balances(FUNDER, {TOKEN: "v2"})


def receipt_data(protocol, now):
    def log(contract, topics, words, idx):
        return {"address": contract, "topics": topics, "logIndex": hex(idx), "blockNumber": "0x10",
                "transactionHash": TX, "blockHash": BH, "data": "0x" + "".join(f"{w:064x}" for w in words)}
    logs = [log(next(iter(chain.EXCHANGES[protocol])), [chain.ORDER_FILLED, ORDER, OWNER, ZERO],
                [1, int(TOKEN), 1400000, 711000, 1000, 0, 0], 1),
            log(chain.CONTRACTS[protocol], [chain.SINGLE, ZERO, OWNER, ZERO], [int(TOKEN), 1400000], 2),
            log(chain.PUSD, [chain.TRANSFER, ZERO, OWNER], [710000], 3)]
    receipt = {"status": "0x1", "blockHash": BH, "transactionHash": TX, "blockNumber": "0x10", "logs": logs}
    row = {"type": "TRADE", "side": "SELL", "proxy_wallet": FUNDER, "timestamp": now, "token_id": TOKEN,
           "transaction_hash": TX, "size": "1.4", "condition_id": COND}
    return receipt, row


@pytest.mark.parametrize("protocol", ["v1", "v2"])
def test_sale_needs_final_matching_order_shares_and_net_cash(protocol):
    now = int(time.time())
    block = chain.WalletBlock("rpc", "0x14", BH, now, {})
    receipt, row = receipt_data(protocol, now-2)
    def read():
        return chain.sale_receipt(FUNDER, TOKEN, protocol, [row], receipt, block)
    assert (read().qty, read().net, read().order_hashes) == (1400000, 710000, {ORDER})
    for field, value in (("status", "0x0"), ("blockNumber", "0x18"), ("transactionHash", BH)):
        old, receipt[field] = receipt[field], value
        with pytest.raises(ValueError):
            read()
        receipt[field] = old
    receipt["logs"].append(receipt["logs"][1])
    with pytest.raises(ValueError):
        read()
    receipt["logs"].pop()
    receipt["logs"][-1]["data"] = "0x" + f"{709999:064x}"
    with pytest.raises(ValueError, match="到账"):
        read()


def test_activity_scan_waits_for_canonical_receipt_and_skips_known_transaction(monkeypatch):
    now = int(time.time())
    receipt, row = receipt_data("v2", now-10)
    block = chain.WalletBlock("rpc", "0x14", BH, now, {})
    monkeypatch.setattr(chain, "pages", lambda *args, **kw: [row])
    canonical = {"hash": TX, "timestamp": hex(now-10)}
    monkeypatch.setattr(chain, "rpc", lambda url, method, params: receipt if method.endswith("Receipt") else canonical)
    def read(known):
        return chain.read_sales(FUNDER, {TOKEN: (COND, "v2")}, block, {TOKEN: now-60}, known)
    assert read(set()) == ({}, {TOKEN})
    canonical["hash"] = BH
    sales, incomplete = read(set())
    assert not incomplete and [r.net for r in sales[TOKEN]] == [710000]
    assert read({TX}) == ({}, set())


def seed(ledger, qty, basis, at):
    with ledger.connection(write=True) as db:
        db.execute("UPDATE control SET wallet='wallet'")
        db.execute("""INSERT INTO positions(token,cond,grp,slug,title,outcome,qty,basis)
                   VALUES(?,?,'BTC','abc','Market','Yes',?,?)""", (TOKEN, COND, qty, basis))
        db.execute("""INSERT INTO orders(external_id,action,token_id,created_at,updated_at,state,amount,limit_price,context)
                   VALUES('original','BUY',?,?,?,'FILLED',?,0.5,?)""",
                   (TOKEN, at, at+1, basis, json.dumps({"protocol": "v2"})))
        db.execute("INSERT INTO fills VALUES('original','polygon:'||?,?,?,0)", (BH, qty, basis))


@pytest.fixture
def env(tmp_path, monkeypatch):
    manager = CopyAccounts(Rig(tmp_path).runner)
    now = int(time.time())-3
    sale = chain.WalletSale(TX, TOKEN, now-6, 16, BH, 1400000, 710000, frozenset([ORDER]))
    e = SimpleNamespace(manager=manager, block=chain.WalletBlock("rpc", "0x14", BH, now, {TOKEN: 1500}),
                        sale=sale, sales=[sale], now=now, calls=[])
    monkeypatch.setenv("POLYBOT2OTHER_LIVE_FUNDER_ADDRESS", FUNDER)
    monkeypatch.setattr(sync, "read_balances", lambda wallet, protocols: e.block)
    def read_sales(wallet, markets, block, start, known):
        e.calls.append(known)
        return {TOKEN: [r for r in e.sales if r.tx not in known]}, set()
    monkeypatch.setattr(sync, "read_sales", read_sales)
    return e


def test_unique_source_books_exact_cost_and_proceeds_once_and_survives_restart(env):
    m = env.manager
    seed(m.primary, 1401500, 700750, env.now-60)
    m.wallet_sync.refresh()
    assert m.primary.status()["positions"][0]["qty"] == 1500
    assert m.primary.status()["open_basis"] == 750
    assert m.primary.realized_pnl() == 10000
    assert m.primary.status()["order_count"] == m.primary.status()["filled_count"] == 1
    assert m.wallet_sync.peer_shares(WALLET, TOKEN, 1500) == 0
    assert m.runner.wallet["balance"] == 100
    restarted = CopyAccounts(m.runner)
    restarted.wallet_sync.refresh()
    history = restarted.wallet_sync.sale_history(restarted.all())
    assert [(r["leader"], r["qty"], r["cash"], r["basis_sold"]) for r in history] == [
        (WALLET, 1400000, 710000, 700000)]
    m.primary.record_wallet_sales(FUNDER, [env.sale], [WALLET], {"title": "x", "outcome": "Yes"}, assign=True)
    assert m.primary.realized_pnl() == 10000
    with pytest.raises(ValueError, match="冲突"):
        m.primary.record_wallet_sales(FUNDER, [replace(env.sale, net=1)], [WALLET], {}, assign=True)


def test_shared_sale_reported_once_without_assigning_cost_or_selling_other_source(env):
    m = env.manager
    peer = m.remember(OTHER, "Other").worker
    seed(m.primary, 1400000, 700000, env.now-60)
    seed(peer.ledger, 1500, 750, env.now-90)
    for _ in range(2):
        m.wallet_sync.refresh()
    states = [dict(p, leader=x.wallet, leader_name=x.name) for x in m.all() for p in x.worker.status()["positions"]]
    positions, reviews = m.wallet_sync.project(states)
    assert not positions and [r["wallet_qty"] for r in reviews] == [1500]
    assert set(reviews[0]["leaders"]) == {WALLET, OTHER}
    assert sum(l.realized_pnl() for l in (m.primary, peer.ledger)) == 0
    assert len(m.wallet_sync.sale_history(m.all())) == 1
    assert m.primary.wallet_sales(FUNDER)[0]["basis_sold"] is None
    with peer.ledger.connection() as db, pytest.raises(ValueError, match="归属待核对"):
        peer._sell_position(db, TOKEN, "wallet")
    peer.payout_reader = lambda p: SCALE
    peer._settle_one()
    assert peer.ledger.status()["open_basis"] == 750
    assert m.wallet_sync.peer_shares(WALLET, TOKEN, 1400000) is None


def test_missing_evidence_local_fills_and_recent_activity_do_not_rewrite_inventory(env, monkeypatch):
    m = env.manager
    seed(m.primary, 1401500, 800000, env.now-60)
    for missing in ([], [replace(env.sale, tx=BH)], [replace(env.sale, order_hashes={"original"})]):
        env.sales = missing
        m.wallet_sync.refresh()
        assert m.primary.wallet_sales(FUNDER) == [] and m.primary.status()["open_basis"] == 800000
        assert m.wallet_sync.peer_shares(WALLET, TOKEN, 1401500) is None
    row = {**m.primary.status()["positions"][0], "leader": WALLET, "leader_name": "Tsamam"}
    m.wallet_sync.checked = ("wallet", time.time()-sync.BLOCK_TTL-1, {})
    assert m.wallet_sync.project([row])[1][0]["wallet_qty"] is None
    env.block = replace(env.block, at=env.now-90)
    env.sales = [env.sale]
    m.wallet_sync.refresh()
    assert m.primary.wallet_sales(FUNDER) == []
    env.block = replace(env.block, at=env.now)
    def offline(*args):
        raise OSError()
    monkeypatch.setattr(sync, "read_sales", offline)
    m.wallet_sync.refresh()
    assert m.wallet_sync.project([row])[1][0]["wallet_qty"] == 1500
    assert m.primary.status()["positions"][0]["qty"] == 1401500


def test_intervening_or_pending_robot_order_defers_attribution(env):
    m = env.manager
    seed(m.primary, 1401500, 700750, env.now-60)
    with m.primary.connection(write=True) as db:
        db.execute("""INSERT INTO orders(external_id,action,token_id,created_at,updated_at,state,amount,limit_price,context)
                      VALUES('other','BUY',?,?,?,'PENDING',100,0.5,'{}')""", (TOKEN, env.now-5, env.now-4))
    m.wallet_sync.refresh()
    assert not m.primary.wallet_sales(FUNDER)
    with m.primary.connection(write=True) as db:
        db.execute("UPDATE orders SET state='FILLED',updated_at=? WHERE external_id='other'", (env.now-3,))
    m.wallet_sync.refresh()
    assert m.primary.wallet_sales(FUNDER)[0]["basis_sold"] is None
    assert m.primary.realized_pnl() == 0


@pytest.mark.parametrize("shared", [False, True])
def test_concurrent_scans_of_same_receipt_do_not_duplicate_cash_or_cost(env, monkeypatch, shared):
    m = env.manager
    seed(m.primary, 1400000 if shared else 1401500, 700750, env.now-60)
    if shared:
        seed(m.remember(OTHER, "Other").worker.ledger, 1500, 750, env.now-80)
    barrier = threading.Barrier(2, timeout=5)
    def simultaneous(*args):
        barrier.wait()
        return {TOKEN: [env.sale]}, set()
    monkeypatch.setattr(sync, "read_sales", simultaneous)
    with ThreadPoolExecutor(max_workers=2) as pool:
        scans = [pool.submit(m.wallet_sync.refresh) for _ in range(2)]
        for scan in scans:
            scan.result()
    rows = m.wallet_sync.sale_history(m.all())
    assert len(rows) == 1 and rows[0]["cash"] == 710000
    assert m.primary.realized_pnl() == (0 if shared else 10000)
    assert m.primary.status()["open_basis"] == (700750 if shared else 750)


def test_partial_failure_rolls_back_receipt_and_position_in_same_transaction(env):
    ledger = env.manager.primary
    seed(ledger, 1401500, 700750, env.now-60)
    second = replace(env.sale, tx=BH, at=env.sale.at+1)
    with pytest.raises(ValueError, match="超过"):
        ledger.record_wallet_sales(FUNDER, [env.sale, second], [WALLET], {"title": "x", "outcome": "Yes"}, assign=True)
    assert ledger.wallet_sales(FUNDER) == []
    assert ledger.status()["positions"][0]["qty"] == 1401500
    assert ledger.realized_pnl() == 0


def test_external_sale_with_offsetting_wallet_purchase_is_journaled_without_guessing_cost(env, monkeypatch):
    m = env.manager
    seed(m.primary, 1401500, 700750, env.now-60)
    env.block = replace(env.block, balances={TOKEN: 1401500})
    calls = []
    def delayed(wallet, markets, block, starts, known):
        calls.append(starts[TOKEN])
        return ({}, {TOKEN}) if len(calls) == 1 else ({TOKEN: [env.sale]}, set())
    monkeypatch.setattr(sync, "read_sales", delayed)
    m.wallet_sync.refresh()
    assert not m.primary.wallet_sales(FUNDER) and m.wallet_sync.peer_shares(WALLET, TOKEN, 1401500) is None
    m.wallet_sync.refresh()
    m.wallet_sync.refresh()
    assert calls == [env.now-60, env.now-60]
    history = m.wallet_sync.sale_history(m.all())
    assert len(history) == 1 and history[0]["cash"] == 710000 and history[0]["basis_sold"] is None
    assert m.primary.status()["open_basis"] == 700750 and m.primary.realized_pnl() == 0
    assert m.wallet_sync.peer_shares(WALLET, TOKEN, 1401500) is None
