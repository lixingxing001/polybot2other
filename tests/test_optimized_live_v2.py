"""BTC 优化版实盘用合成钱包、内存 HTTP 和临时 SQLite 验收。"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import json
import threading
import time

import httpx
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak
from py_clob_client_v2.clob_types import ApiCreds, BalanceAllowanceParams
from py_clob_client_v2.order_builder.builder import ExchangeOrderBuilderV2

import test_managed_live as fixtures
from polybot2other.copy_live_protocol import EXCHANGE_V3
from polybot2other.managed_live_client import ManagedClobClient, ManagedExchange
from polybot2other.managed_live_store import ManagedLiveStore, OPTIMIZED_LIVE
from polybot2other.optimized_live_redemptions import verified_payout, V2_ROUTES
from polybot2other.copy_wallet_chain import CONTRACTS, PUSD, BATCH, SINGLE, TRANSFER


class OptimizedLiveTests(TestCase):
    setUp = fixtures.ManagedLiveTests.setUp

    def offline_market(self):
        self.market = replace(self.market, condition_id="0x"+"a"*64, up_token="123", down_token="456")
        self.feed.market = self.market
        exchange = ManagedExchange(self.settings)
        exchange.http.close()
        meta = dict(c=self.market.condition_id, v="v2", ao=True, mts=.01, mos=5, nr=False,
                    t=[{"t":"123","o":"Up"},{"t":"456","o":"Down"}], fd={"r":.07,"e":1,"to":True})
        gamma = dict(slug=self.market.round_id, conditionId=self.market.condition_id, version="v2",
                     positionIds='["123","456"]', outcomes='["Up","Down"]', negRisk=False,
                     acceptingOrders=True, active=True, closed=False, enableOrderBook=True, feesEnabled=True)
        raw_book = dict(version="v2", market=self.market.condition_id, asset_id="123", min_order_size="5",
                        tick_size="0.01", neg_risk=False, bids=[{"price":".39","size":"50"}],
                        asks=[{"price":".40","size":"55"}])
        self.posts, self.signed, self.assets = [], [], []
        self.authorized = EXCHANGE_V3
        self.age = 0
        def transport(request):
            path = request.url.path
            if path.startswith("/markets/slug/"): body = gamma
            elif path.startswith("/clob-markets/"): body = meta
            elif path == "/book": body = {**raw_book,"timestamp":str(int((time.time()-self.age)*1000))}
            elif path == "/balance-allowance":
                self.assets.append(request.url.params.get("asset_type"))
                body = {"balance":"200000000","allowances":{self.authorized:"200000000"}}
            elif path == "/data/orders": body = {"data":[],"next_cursor":"LTE="}
            elif path == "/order" and request.method == "POST":
                self.posts.append(json.loads(request.content))
                body = {"success":True,"orderID":self.signed[-1].external_id,"status":"live"}
            else: raise AssertionError("unexpected offline request "+path)
            return httpx.Response(200,json=body)
        exchange.http = httpx.Client(transport=httpx.MockTransport(transport))
        self.addCleanup(exchange.http.close)
        client = ManagedClobClient(exchange.http, host="https://offline.invalid", chain_id=137,
            key="1"*64, signature_type=2, funder="0x"+"2"*40, creds=ApiCreds("offline","dGVzdA==","fake"))
        sdk = exchange.legacy._sdk()
        exchange.client = lambda: (sdk,client)
        exchange.legacy.readiness_errors = Mock(return_value=[])
        exchange.legacy._balance_allowance_params = lambda _,asset,token_id=None: BalanceAllowanceParams(asset_type=asset,token_id=token_id)
        def submit(prepared):
            self.signed.append(prepared)
            return ManagedExchange.submit(exchange,prepared)
        exchange.submit = submit
        self.manager.exchange = exchange
        self.manager.update_settings({"enabled":True,"strategies":{OPTIMIZED_LIVE:{"enabled":True}}})
        return exchange, client, raw_book

    def test_coordinator_v2_buy_sell_original_hash_receipt_and_single_booking(self):
        exchange, client, _ = self.offline_market()
        self.store.update_config({"strategies":{OPTIMIZED_LIVE:{"stake_dollars":10.}}})
        self.manager.tick()
        self.assertEqual(len(self.posts),1,self.manager.last_signal[OPTIMIZED_LIVE])
        order = self.store.active_orders(OPTIMIZED_LIVE)[0]
        self.assertEqual((order["action"],order["requested_cash"],order["state"]),("BUY",10.,"PENDING"))
        self.assertEqual(self.store.optimized_capital()["available"],90.)
        # 实际签名金额应突破原来的固定限制，同时给成交费用留出空间。
        signed_cash = int(self.posts[0]["order"]["makerAmount"])
        self.assertGreater(signed_cash, 5_000_000)
        self.assertLess(signed_cash, 10_000_000)
        info = json.loads(order["execution_context_json"])
        self.assertEqual((info["protocol"],info["domain_version"],info["exchange"]),("v2","3",EXCHANGE_V3))
        confirmed = {"fills":[{"trade_id":"actual-buy","shares":10,"price":.40,"notional":4.,
                              "fee":.04,"fee_source":"polygon_order_filled_v3"}],"terminal":True,"no_fill":False,"status":"MATCHED"}
        exchange.reconcile = Mock(return_value=confirmed)
        with patch.object(exchange,"market_info",side_effect=AssertionError("receipt must use original domain")):
            self.manager.reconcile()
            self.manager.reconcile()
        self.assertEqual(exchange.reconcile.call_args.args[2], info)
        self.assertEqual(len(self.store.positions(OPTIMIZED_LIVE)),1)
        self.assertEqual(self.store.optimized_capital()["available"],95.96)
        pos = self.store.positions(OPTIMIZED_LIVE)[0]
        recovered = self.manager.close_position(OPTIMIZED_LIVE,pos["id"])
        self.assertEqual((recovered["state"],recovered["action"]),("PENDING","SELL"))
        self.assertEqual(len(self.posts),2)
        self.assertEqual([p["orderType"] for p in self.posts],["FAK","FAK"])
        self.assertEqual(self.assets,["COLLATERAL","CONDITIONAL-V2"])
        for signed in self.signed:
            builder = ExchangeOrderBuilderV2(EXCHANGE_V3,137,client.signer,domain_version="3")
            typed = encode_typed_data(full_message=builder.build_order_typed_data(signed.signed))
            self.assertEqual(Account.recover_message(typed,signature=signed.signed.signature),client.signer.address())
            self.assertEqual("0x"+keccak(b"\x19"+typed.version+typed.header+typed.body).hex(),signed.external_id)
        exchange.reconcile.return_value = {**confirmed,"fills":[{**confirmed["fills"][0],
            "trade_id":"actual-sell","notional":3.9,"price":.39,"fee":.03}]}
        self.manager.reconcile()
        self.manager.reconcile()
        self.assertEqual(self.store.optimized_capital()["available"],99.83)

    def test_v2_keeps_other_strategies_closed_and_rejects_invalid_book_or_allowance(self):
        exchange, _, book = self.offline_market()
        self.manager.update_settings({"strategies":{"MAIN":{"enabled":True}}})
        for changes, age, spender in (({"asset_id":"456"},0,EXCHANGE_V3),({"version":"v1"},0,EXCHANGE_V3),
                                     ({},4,EXCHANGE_V3),({},0,"0x"+"5"*40)):
            with self.subTest(changes=changes, age=age, spender=spender), patch.dict(book,changes):
                self.manager._retry_after.clear()
                self.age, self.authorized = age, spender
                self.manager.tick()
                self.assertFalse(self.posts)
                self.assertFalse(self.store.active_orders())
        self.assertIn("新的交易协议",self.manager.last_signal["MAIN"]["reason"])

    def test_cash_reservations_concurrent_restart_partial_fill_and_claim(self):
        self.assertEqual(self.store.optimized_capital()["available"],100.)
        for i in range(19):
            market=replace(self.market,round_id="other-"+str(i))
            self.store.prepare_order(str(i),OPTIMIZED_LIVE,market,"up","Up","BUY",.5,cash=5)
        self.assertEqual(self.store.optimized_capital()["available"],5.)
        second = ManagedLiveStore(self.store.path)
        self.addCleanup(second.conn.close)
        barrier = threading.Barrier(2)
        def attempt(store, ident):
            barrier.wait()
            try:
                return store.prepare_order(ident,OPTIMIZED_LIVE,replace(self.market,round_id=ident),"up","Up","BUY",.5,cash=5)
            except ValueError:
                return None
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(attempt,s,str(i)) for i,s in enumerate((self.store,second),start=40)]
            winners = [f.result() for f in futures if f.result() is not None]
        self.assertEqual(len(winners),1)
        self.assertEqual(second.optimized_capital()["available"],0.)
        for o in self.store.active_orders():
            self.store.set_order_state(o["id"],"CANCELED")
        with self.assertRaises(ValueError):
            self.store.prepare_order("oversize",OPTIMIZED_LIVE,self.market,"up","Up","BUY",.5,cash=5.01)
        order = self.store.prepare_order("valid",OPTIMIZED_LIVE,self.market,"up","Up","BUY",.5,cash=5.)
        for _ in range(2):
            self.store.apply_confirmed_fill(order["id"],"partial",8,.5,.04,"test",notional=4.)
        self.store.set_order_state(order["id"],"QUARANTINED")
        self.assertEqual(self.store.optimized_capital()["available"],95.)
        self.store.set_order_state(order["id"],"FILLED")
        self.store.resolve(self.market.round_id,"Up")
        self.assertEqual(self.store.optimized_capital()["available"],95.96)
        self.store.reset_loss_limit(OPTIMIZED_LIVE)
        self.assertEqual(second.optimized_capital()["available"],95.96)
        pos=self.store.optimized_pending_redemptions()[0]
        for _ in range(2): self.store.credit_optimized_redemption(pos,"0x"+"4"*64,8_000_000)
        self.assertEqual(second.optimized_capital()["available"],100.)
        self.assertEqual(second.optimized_pending_redemptions(),[])

    def test_redemption_requires_finalized_burn_and_wallet_cash(self):
        tx, bh, owner = "0x"+"4"*64, "0x"+"b"*64, "0x"+"2"*40
        word = lambda n: f"{n:064x}"
        wallet_topic="0x"+owner[2:].zfill(64)
        base=dict(transactionHash=tx,blockNumber="0x10",blockHash=bh)
        burn=dict(base, address=CONTRACTS["v2"], topics=[SINGLE,wallet_topic,wallet_topic,"0x"+word(0)],
                  logIndex="0x1",data="0x"+word(123)+word(8_000_000))
        cash=dict(base, address=PUSD, topics=[TRANSFER,"0x"+word(4),wallet_topic],
                  logIndex="0x2",data="0x"+word(8_000_000))
        block=SimpleNamespace(height="0x11")
        def verify(logs):
            return verified_payout(dict(base,status="0x1",logs=logs),owner,"123","v2",8_000_000,tx,block)
        self.assertTrue(verify([burn,cash]))
        from eth_abi import encode
        router, module = sorted(V2_ROUTES)[:2]
        pull = dict(burn,topics=[SINGLE,router,wallet_topic,router])
        routed = dict(burn,topics=[BATCH,router,router,module],logIndex="0x3",
                      data="0x"+encode(["uint256[]","uint256[]"],[[123],[8_000_000]]).hex())
        destroyed = dict(burn,topics=[SINGLE,module,module,"0x"+word(0)],logIndex="0x4")
        self.assertTrue(verify([pull,routed,destroyed,cash]))
        self.assertFalse(verify([pull,routed,cash]))
        self.assertFalse(verify([pull,dict(routed,topics=[BATCH,router,router,wallet_topic]),destroyed,cash]))
        for logs in ([burn],[cash],[burn,cash,cash],[dict(burn,removed=True),cash],
                     [burn,dict(cash,data="0x"+word(7_999_999))]):
            self.assertFalse(verify(logs))
