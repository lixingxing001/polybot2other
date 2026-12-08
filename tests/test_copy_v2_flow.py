"""跟单从新信号、SDK 签名到 SQLite 入账的离线回归。"""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from py_clob_client_v2.clob_types import ApiCreds, AssetType, BalanceAllowanceParams, OrderType, PartialCreateOrderOptions, TradeParams
from py_clob_client_v2.order_builder.builder import ExchangeOrderBuilderV2
from py_clob_client_v2.order_utils import Side

from polybot2other.copy_live_broker import CopyLiveBroker
from polybot2other.copy_live_protocol import exchange_domain
from polybot2other.live import PolymarketLiveClient
from polybot2other.managed_live_client import ManagedClobClient, ManagedExchange

from test_copy_live_worker import Rig
from test_managed_live_receipts import OWNER, TOKEN, TX, TX2, event, receipt


@pytest.mark.parametrize("protocol", ["v2", "v1"])
def test_low_price_copy_full_flow_recovers_lost_buy_ack_then_sells_half(tmp_path, monkeypatch, protocol):
    rig = Rig(tmp_path)
    condition = "0x"+"a"*64
    domain, contract = exchange_domain(protocol, False)
    monkeypatch.setenv("POLYBOT2OTHER_LIVE_FUNDER_ADDRESS", OWNER)
    monkeypatch.setattr("polybot2other.copy_live_broker.time.time", rig.clock)
    ids = [TOKEN, str(int(TOKEN)+1)]
    gamma = dict(slug="market", conditionId=condition, version=protocol, outcomes='["Up","Down"]',
                 clobTokenIds=json.dumps(ids), active=True, closed=False, acceptingOrders=True,
                 enableOrderBook=True, negRisk=False, feesEnabled=True)
    if protocol == "v2":
        gamma.update(positionIds=ids, clobTokenIds='["111","222"]')
    meta = dict(c=condition, v=protocol, t=[{"t": ids[0], "o":"Up"}, {"t": ids[1], "o":"Down"}],
                ao=True, mts=0.01, mos=5, fd={"r":.01, "e":1})
    orders, trades, receipts = {}, [], {}
    sell = False

    def transport(request):
        path = request.url.path
        if request.method == "POST" and path == "/order":
            body = json.loads(request.content)
            wire = body["order"]
            assert body["orderType"] == "FAK" and wire["tokenId"] == TOKEN
            side = wire["side"]
            buy = side == "BUY"
            builder = ExchangeOrderBuilderV2(contract, 137, client.signer, domain_version=domain)
            msg = SimpleNamespace(**{**wire, "side": int(not buy)})
            order_hash = builder.build_order_hash(builder.build_order_typed_data(msg))
            assert order_hash not in orders
            with rig.worker.ledger.connection() as db:
                durable = db.execute("SELECT state,context FROM orders WHERE external_id=?", (order_hash,)).fetchone()
                assert durable["state"] == "SUBMITTING" and json.loads(durable["context"])["protocol"] == protocol
            making, taking = int(wire["makerAmount"]), int(wire["takerAmount"])
            qty, paid = (taking, making) if buy else (making, taking)
            assert (qty, paid) == ((100_000_000, 1_000_000) if buy else (50_000_000, 1_000_000))
            tx, fee = (TX, 9_900) if buy else (TX2, 9_800)
            size = str(qty // 1_000_000)
            orders[order_hash] = {"id":order_hash, "size_matched":size, "status":"MATCHED"}
            trades.append(dict(id=side, taker_order_id=order_hash, asset_id=TOKEN, side=side,
                               status="CONFIRMED", size=size, transaction_hash=tx))
            log = event(shares=qty, notional=paid, fee=fee, side=side, exchange=contract,
                        tx_hash=tx, order_hash=order_hash)
            receipts[tx] = receipt(log, log, tx=tx)
            if buy:
                # 已撮合但响应丢失：重启只能按已有哈希读取并核对。
                raise httpx.ReadTimeout("offline lost ack")
            data = {"orderID":order_hash, "success":True, "status":"MATCHED",
                    "tradeIDs":[side], "transactionsHashes":[tx]}
        elif request.method == "POST":
            rpc = json.loads(request.content)
            assert rpc["method"] in ("eth_chainId", "eth_getTransactionReceipt")
            data = {"result": "0x89" if rpc["method"] == "eth_chainId" else receipts[rpc["params"][0]]}
        elif path == "/markets/slug/market":
            data = gamma
        elif path == "/clob-markets/"+condition:
            data = meta
        elif path == "/book":
            assert request.url.params["token_id"] == TOKEN
            level = [{"price": "0.02" if sell else "0.01", "size": "500"}]
            data = dict(market=condition, asset_id=TOKEN, timestamp=str(rig.clock()*1000), neg_risk=False,
                        version=protocol, tick_size="0.01", min_order_size="5",
                        asks=[] if sell else level, bids=level if sell else [])
        elif path == "/balance-allowance":
            expected = ("CONDITIONAL-V2" if protocol == "v2" else "CONDITIONAL") if sell else "COLLATERAL"
            assert request.url.params["asset_type"] == expected
            data = {"balance":"100000000", "allowances":{contract:"100000000"}}
        elif path.startswith("/data/order/"):
            data = orders[path.rsplit("/", 1)[-1]]
        else:
            assert path == "/data/trades"
            data = {"next_cursor":"LTE=", "data":trades + trades}
        return httpx.Response(200, json=data)

    with httpx.Client(transport=httpx.MockTransport(transport)) as http:
        exchange = ManagedExchange.__new__(ManagedExchange)
        exchange.http = http
        exchange.settings = SimpleNamespace(clob_url="https://clob.invalid", gamma_url="https://gamma.invalid",
                                            live_trading_runtime_enabled=True, live_trading_chain_id=137)
        exchange.legacy = PolymarketLiveClient(exchange.settings)
        monkeypatch.setattr(exchange.legacy, "readiness_errors", lambda: [])
        client = ManagedClobClient(http, host=exchange.settings.clob_url, key="1"*64, chain_id=137,
                                   creds=ApiCreds("offline", "dGVzdA==", "test"), funder=OWNER, signature_type=2)
        sdk = dict(OrderType=OrderType, Side=Side, AssetType=AssetType, TradeParams=TradeParams,
                   BalanceAllowanceParams=BalanceAllowanceParams, PartialCreateOrderOptions=PartialCreateOrderOptions)
        exchange.client = Mock(return_value=(sdk, client))
        rig.runner.exchange = exchange
        rig.broker = CopyLiveBroker(exchange)
        rig.worker = rig.make_worker()
        rig.enable()
        rig.advance()
        rig.signal("first", token=TOKEN, cond=condition, notional=1)
        rig.rows[-1]["price"] = 10_000
        rig.worker.step()
        assert len(orders) == 1 and rig.worker.status()["pending_count"] == 1
        with rig.worker.ledger.connection() as db:
            pending = db.execute("SELECT state,ack_id,context FROM orders").fetchone()
            assert pending["state"] == "UNKNOWN" and pending["ack_id"] is None
            assert json.loads(pending["context"])["first_buy_uplift"] is True
        # 原预算 4 美分，首次提到含费最多 1.01 美元，仍在单市场 10 美元上限内。
        assert rig.worker.status()["exposure"]["open_buy_reserved"] == 1_010_000
        rig.advance()
        rig.broker = CopyLiveBroker(exchange)
        rig.worker = rig.make_worker()
        rig.worker.step()
        rig.worker.step()
        after_buy = rig.worker.status()
        assert len(orders) == 1 and after_buy["filled_count"] == 1
        assert after_buy["positions"][0]["qty"] == 100_000_000 and after_buy["open_basis"] == 1_009_900
        sell = True
        rig.advance()
        rig.signal("reduce", token=TOKEN, cond=condition, side="SELL", size=50, before=100)
        rig.rows[-1]["price"] = 20_000
        rig.worker.step()
        rig.worker.step()
        rig.broker = CopyLiveBroker(exchange)
        rig.worker = rig.make_worker()
        rig.advance()
        rig.worker.step()
        final = rig.worker.status()
        assert final["filled_count"] == len(orders) == 2 and final["pending_count"] == 0
        assert final["positions"][0]["qty"] == 50_000_000
        assert final["open_basis"] == 504_950 and final["realized_pnl"] == 485_250
        with rig.worker.ledger.connection() as db:
            assert db.execute("SELECT count(*) FROM signals").fetchone()[0] == 2
            assert db.execute("SELECT count(*) FROM fills").fetchone()[0] == 2
        if protocol == "v2":
            # 余下 50 份每份兑付 0.42 pUSD。重复运行不重复累计待兑付金额。
            rig.payout = 420_000
            rig.advance(31)
            rig.worker.step()
            rig.worker.step()
            settled = rig.worker.status()
            assert settled["settled_claim_value"] == 21_000_000 and not settled["positions"]
            assert settled["realized_pnl"] == 20_980_300
