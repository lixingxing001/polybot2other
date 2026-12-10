import json
from decimal import Decimal
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("py_clob_client_v2")
import httpx
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak
from py_clob_client_v2.clob_types import ApiCreds, AssetType, BalanceAllowanceParams, OrderType, PartialCreateOrderOptions
from py_clob_client_v2.order_builder.builder import ExchangeOrderBuilderV2, OrderBuilder, get_contract_config
from py_clob_client_v2.order_utils import Side
from py_clob_client_v2.signer import Signer

from polybot2other.copy_live_broker import CopyLiveBroker, CopyUnsupported, CopyWait
from polybot2other.copy_live_protocol import EXCHANGE_V3
from polybot2other.managed_live_client import ManagedClobClient, ManagedExchange


@pytest.fixture
def setup_broker(monkeypatch):
    now = 2_000_000.0
    clock = Mock(return_value=now)
    monkeypatch.setattr("polybot2other.copy_live_broker.time.time", clock)
    condition = "0x" + "a" * 64
    signal = dict(token="123", cond=condition, slug="election", outcome="Yes",
                  side="BUY", at=int(now)-1, seen_ms=int(now*1000)-700, price=500_000)
    gamma = dict(slug="election", conditionId=condition, version="v1", clobTokenIds='["123","456"]',
                 outcomes='["Yes","No"]', active=True, closed=False, acceptingOrders=True,
                 enableOrderBook=True, negRisk=False, feesEnabled=True)
    meta = dict(c=condition, t=[{"t":"123","o":"Yes"}, {"t":"456","o":"No"}], v="v1", ao=True,
                mts=0.01, mos=5, fd={"r":0.01, "e":1})
    book = dict(market=condition, asset_id="123", timestamp=str(int(now*1000)-600),
                bids=[{"price":"0.5","size":"8.29"}], asks=[{"price":"0.51","size":"8.29"}],
                min_order_size="5", tick_size="0.01", neg_risk=False)
    exchange, client = Mock(), Mock()
    exchange.settings = SimpleNamespace(clob_url="https://clob.example", gamma_url="https://gamma.example",
                                        live_trading_runtime_enabled=True, live_trading_chain_id=137)
    exchange.legacy.readiness_errors.return_value = []
    client.get_clob_market_info.return_value = meta
    client.get_open_orders.return_value = []
    spender = get_contract_config(137).exchange_v2
    client.get_balance_allowance.return_value = {"balance":"500000000", "allowances":{spender:"500000000"}}
    # Offline deterministic test signer; create_order signs in memory and the mocked exchange never posts.
    client.signer = Signer("0x" + "1"*64, 137)
    builder = OrderBuilder(client.signer)
    client.create_order.side_effect = lambda args, opts: builder.build_order(args, opts, version=2)
    client.create_market_order.side_effect = lambda args, opts: builder.build_market_order(args, opts, version=2)
    exchange.client.return_value = (dict(AssetType=AssetType, Side=Side,
                                         PartialCreateOrderOptions=PartialCreateOrderOptions), client)
    exchange._prepared.side_effect = ManagedExchange._prepared

    def get(url, **kwargs):
        response = Mock()
        response.json.return_value = gamma if url.startswith("https://gamma.") else book
        return response

    exchange.http.get.side_effect = get
    return CopyLiveBroker(exchange), signal, gamma, meta, book, client, clock


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_signed_copy_sizes_fak_and_reconciles_by_original_hash(setup_broker, side):
    broker, signal, _, _, book, client, clock = setup_broker
    signal["side"] = side
    if side == "BUY":
        signal["price"] = 510_000
    order, ctx = broker.prepare(signal, 10_000_000)
    assert ctx["limit"] == (.51 if side == "BUY" else .5)
    shares = order.signed.takerAmount if side == "BUY" else order.signed.makerAmount
    assert int(shares) == (8_274_500 if side == "BUY" else 8_290_000)
    assert ctx["first_buy_uplift"] is False
    assert 0 < ctx["amount_micro"] <= 10_000_000
    assert len(order.external_id) == 66 and not order.post_only
    broker.exchange.submit.assert_not_called()
    broker.submit(order)
    broker.exchange.submit.assert_called_once_with(order)
    result = {"terminal": False, "fills":[]}
    broker.exchange.reconcile.return_value = result
    row = {"token_id":"123", "external_id":order.external_id, "action":side, "state":"UNKNOWN"}
    assert broker.reconcile(row, json.loads(json.dumps(ctx))) == result
    passed, market, info = broker.exchange.reconcile.call_args.args
    assert passed["external_id"] == order.external_id and passed["strategy_id"] == "TSAMAM_COPY_LIVE"
    assert market.condition_id == signal["cond"] and info["fee_rate"] == .01


@pytest.mark.parametrize("source", ["gamma-v2","gamma-missing","wrong-token","wrong-outcome","clob-v2","book-v2"])
def test_protocol_selection_and_market_identity_before_signing(setup_broker, source):
    broker, signal, gamma, meta, book, client, _ = setup_broker
    if source == "gamma-v2":
        gamma.update(version="v2", positionIds=["123","456"])
    if source == "gamma-missing":
        gamma.pop("version")
    if source == "wrong-token":
        gamma["clobTokenIds"] = '["321", "654"]'
    if source == "wrong-outcome":
        signal["outcome"] = "No"
    if source == "clob-v2":
        meta["v"] = "v2"
    if source == "book-v2":
        book["version"] = "v2"
    with pytest.raises(CopyUnsupported):
        broker.prepare(signal, 10_000_000)
    client.create_order.assert_not_called()
    client.create_market_order.assert_not_called()


@pytest.mark.parametrize("situation,isdust", [
    ("minimum",True), ("sell-minimum",True), ("depth",False), ("fees",False),
    ("stale",False), ("quote-before-signal",False), ("other-spender",False), ("spent",False),
])
def test_rejections_do_not_sign_or_post(setup_broker, situation, isdust):
    broker, signal, _, _, book, client, _ = setup_broker
    amount = 10_000_000
    signal["price"] = 510_000
    if situation == "minimum": amount = 500_000
    if situation == "sell-minimum":
        amount, signal["side"], signal["price"] = 4_000_000, "SELL", 500_000
    if situation == "depth": book["asks"][0]["size"] = "4.9"
    if situation == "fees": signal["price"] = 505_000  # Ask exactly at gross ceiling; fees push it above.
    if situation == "stale": signal["at"] -= 92
    if situation == "quote-before-signal": book["timestamp"] = str(signal["seen_ms"]-1)
    if situation == "other-spender": client.get_balance_allowance.return_value["allowances"] = {"0xabc":"500000000"}
    if situation == "spent": client.get_balance_allowance.return_value["balance"] = "0"
    with pytest.raises(CopyWait) as waiting:
        broker.prepare(signal, amount)
    assert waiting.value.dust is isdust
    client.create_order.assert_not_called()
    client.create_market_order.assert_not_called()
    broker.exchange.submit.assert_not_called()


def test_expiry_before_post_and_signed_amount_mismatch(setup_broker):
    broker, signal, _, _, _, client, clock = setup_broker
    signal["price"] = 510_000
    order, ctx = broker.prepare(signal, 10_000_000)
    signed = deepcopy(order.signed)
    signed.takerAmount = str(int(signed.takerAmount)+1)
    client.create_market_order.side_effect = None
    client.create_market_order.return_value = signed
    with pytest.raises(CopyUnsupported):
        broker.prepare(signal, 10_000_000)
    clock.return_value = ctx["expires_at"]
    assert broker.submit(order)["rejected"] is True
    broker.exchange.submit.assert_not_called()


def test_sell_preserves_other_followers_shares_when_wallet_changed_since_sync(setup_broker):
    broker, signal, _, _, _, client, _ = setup_broker
    signal.update(side="SELL", price=500000, peer_qty=6000000, qty=10000000, basis=4500000)
    client.get_balance_allowance.return_value["balance"] = "10000000"
    with pytest.raises(CopyWait, match="最低份额"):
        broker.prepare(signal, 10000000)
    with pytest.raises(CopyWait, match="最低卖出份额"):
        broker.preview_manual_sell(signal)
    client.create_order.assert_not_called()
    client.get_balance_allowance.return_value["balance"] = "12000000"
    assert broker.preview_manual_sell(signal)["qty"] == 6000000


@pytest.mark.parametrize("ask,tick,gross,shares,fee_reserve", [
    ("0.51","0.01",2_550_000,5_000_000,25_500),
    ("0.11","0.01",1_000_000,9_090_900,10_000),
    ("0.333","0.001",1_670_000,5_015_010,16_700),
])
def test_only_uplift_to_effective_minimum_with_fees(setup_broker, ask, tick, gross, shares, fee_reserve):
    broker, signal, _, meta, book, _, _ = setup_broker
    meta["mts"], book["tick_size"] = tick, tick
    book["asks"] = [{"price":ask,"size":"100"}]
    book["bids"] = []
    signal["price"] = int(Decimal(ask)*1_000_000)
    min_budget = gross + fee_reserve
    order, ctx = broker.prepare(signal, 100_000, first_buy_cap_micro=10_000_000)
    assert int(order.signed.makerAmount) == gross and int(order.signed.takerAmount) == shares
    assert ctx["first_buy_uplift"] and ctx["amount_micro"] == min_budget
    order, ctx = broker.prepare(signal, min_budget, first_buy_cap_micro=min_budget)
    assert not ctx["first_buy_uplift"] and ctx["amount_micro"] == min_budget
    with pytest.raises(CopyWait):
        broker.prepare(signal, 100_000, first_buy_cap_micro=min_budget - 1)


@pytest.mark.parametrize("cause", ["spender", "depth", "slippage", "first-cap", "floor-no-uplift", "sell-no-uplift"])
def test_minimum_does_not_override_authority_price_or_liquidity(setup_broker, cause):
    broker, signal, _, _, book, client, _ = setup_broker
    cap = 10_000_000
    signal["price"] = 510_000
    if cause == "spender": client.get_balance_allowance.return_value["balance"] = "2575499"
    if cause == "depth": book["asks"][0]["size"] = "4.9"
    if cause == "slippage": signal["price"] = 503_000
    if cause == "first-cap": cap = 2_500_000
    if cause == "floor-no-uplift":
        cap = None
        signal["price"] = 50_000
        book.update(asks=[{"price":".05","size":"1000"}],bids=[])
    if cause == "sell-no-uplift": signal["side"] = "SELL"
    with pytest.raises(CopyWait) as waiting:
        broker.prepare(signal, 800_000, first_buy_cap_micro=cap)
    assert waiting.value.dust is (cause in ("floor-no-uplift","sell-no-uplift"))
    client.create_order.assert_not_called()
    client.create_market_order.assert_not_called()


def test_manual_sell_quote_uses_best_bid_depth_and_allocated_cost_without_signing(setup_broker):
    broker, signal, _, _, book, client, clock = setup_broker
    pos = {**signal, "qty": 10_000_000, "basis": 4_000_000}
    book["bids"].append({"price": "0.49", "size": "100"})
    preview = broker.preview_manual_sell(pos)
    assert preview == {
        "token": signal["token"], "position_qty": 10_000_000, "position_basis": 4_000_000,
        "qty": 8_290_000, "basis": 3_316_000, "limit_price": 500_000, "gross": 4_145_000,
        "fee": 20_730, "net": 4_124_270, "pnl": 808_270, "quoted_at": clock(), "expires_at": clock() + 20,
    }
    client.create_order.assert_not_called()
    client.create_market_order.assert_not_called()
    broker.exchange.submit.assert_not_called()

    # More available depth or a better bid can never increase the user-confirmed quantity.
    clock.return_value += 5
    book.update(timestamp=str(int(clock()*1000)), asks=[], bids=[{"price":"0.52", "size":"100"}])
    order, ctx = broker.prepare_manual_sell(pos, preview)
    assert order.action == "SELL" and ctx["amount_micro"] == preview["qty"]
    assert ctx["limit_price"] == 520_000 and ctx["net"] >= preview["net"]
    assert int(order.signed.takerAmount) == ctx["gross"] == 4_310_800
    assert int(order.signed.makerAmount) == preview["qty"]
    assert ctx["expires_at"] <= preview["expires_at"]
    broker.exchange.submit.assert_not_called()
    clock.return_value = ctx["expires_at"]
    assert broker.submit(order)["rejected"] is True
    broker.exchange.submit.assert_not_called()


@pytest.mark.parametrize("blocked", ["bid_drop","depth_drop","fee_rise","expired","old_book","position",
                                    "basis","identity","balance","allowance","closed","v2","no_bids"])
def test_manual_confirm_requires_approved_net_and_quantity_and_current_market(setup_broker, blocked):
    broker, signal, gamma, meta, book, client, clock = setup_broker
    pos = {**signal, "qty": 10_000_000, "basis": 4_000_000}
    preview = broker.preview_manual_sell(pos)
    if blocked == "bid_drop":
        book["bids"][0]["price"] = "0.49"
    elif blocked == "depth_drop":
        book["bids"][0]["size"] = "8.28"
    elif blocked == "fee_rise":
        meta["fd"]["r"] = .02
    elif blocked == "expired":
        clock.return_value = preview["expires_at"]
    elif blocked == "old_book":
        clock.return_value += 4
    elif blocked == "position":
        pos["qty"] += 1
    elif blocked == "basis":
        pos["basis"] -= 1
    elif blocked == "identity":
        pos["token"] = "789"
    elif blocked == "balance":
        client.get_balance_allowance.return_value["balance"] = "8000000"
    elif blocked == "allowance":
        client.get_balance_allowance.return_value["allowances"] = {"not-the-ctf-exchange": "100000000"}
    elif blocked == "closed":
        gamma["acceptingOrders"] = False
    elif blocked == "v2":
        meta["v"] = "v2"
    else:
        book["bids"] = []
    with pytest.raises((CopyUnsupported, CopyWait)):
        broker.prepare_manual_sell(pos, preview)
    client.create_order.assert_not_called()
    broker.exchange.submit.assert_not_called()


def test_manual_preview_checks_owned_shares_market_minimum_and_allowance(setup_broker):
    broker, signal, _, _, book, client, _ = setup_broker
    pos = {**signal, "qty": 5_007_000, "basis": 2_400_000}
    preview = broker.preview_manual_sell(pos)
    assert preview["qty"] == 5_000_000
    pos["qty"] = 18_000_000
    client.get_balance_allowance.return_value["balance"] = "6150000"
    assert broker.preview_manual_sell(pos)["qty"] == 6_150_000
    client.get_balance_allowance.return_value["balance"] = "4999999"
    with pytest.raises(CopyWait):
        broker.preview_manual_sell(pos)
    client.create_order.assert_not_called()
    broker.exchange.submit.assert_not_called()


def test_manual_sell_respects_outstanding_wallet_sells_and_verifies_order_asset(setup_broker):
    broker, signal, _, _, _, client, _ = setup_broker
    pos = {**signal, "qty": 9_000_000, "basis": 4_500_000}
    client.get_balance_allowance.return_value["balance"] = "10000000"
    client.get_open_orders.return_value = [
        {"asset_id": "123", "side": "SELL", "original_size": "5", "size_matched": "1"},
        {"asset_id": "123", "side": "BUY", "original_size": "5", "size_matched": "0"},
    ]
    quote = broker.preview_manual_sell(pos)
    assert quote["qty"] == 6_000_000 and quote["basis"] == 3_000_000
    open_order_params = client.get_open_orders.call_args
    assert open_order_params.args[0].asset_id == "123" and open_order_params.kwargs["only_first_page"] is False
    client.get_open_orders.return_value[0]["asset_id"] = "456"
    with pytest.raises(CopyWait):
        broker.prepare_manual_sell(pos, quote)
    client.create_order.assert_not_called()


def enable_v2(setup_broker):
    broker, signal, gamma, meta, book, client, _ = setup_broker
    # 两组 ID 故意不同，防止签名路径意外改用同一 Gamma 响应内的 CTF 标识。
    gamma.update(version="v2", positionIds=["123", "456"], clobTokenIds='["998","999"]')
    meta["v"] = book["version"] = "v2"
    client.get_balance_allowance.return_value["allowances"] = {EXCHANGE_V3: "500000000"}
    return broker, signal, gamma, meta, book, client


@pytest.mark.parametrize("action,price", [("BUY", "0.51"), ("SELL", "0.50"), ("MANUAL_SELL", "0.50"),
                                         ("BUY", "0.01"), ("SELL", "0.99")])
def test_v2_official_sdk_signs_hashes_and_serializes_fak_offline(setup_broker, action, price):
    broker, signal, _, meta, book, _ = enable_v2(setup_broker)
    book["asks"], book["bids"] = [], []
    book["asks" if action == "BUY" else "bids"] = [{"price": price, "size": "1500"}]
    sdk, _ = broker.exchange.client.return_value
    sdk.update(OrderType=OrderType, BalanceAllowanceParams=BalanceAllowanceParams)
    posts, assets = [], []
    gross = "500000000"

    def transport(request):
        if request.url.path.startswith("/clob-markets/"):
            return httpx.Response(200, json=meta)
        if request.url.path == "/balance-allowance":
            assets.append((request.url.params["asset_type"], request.url.params.get("token_id")))
            return httpx.Response(200, json={"balance": gross, "allowances": {EXCHANGE_V3: gross}})
        if request.url.path == "/data/orders":
            return httpx.Response(200, json={"next_cursor": "LTE=", "data": []})
        assert request.method == "POST" and request.url.path == "/order"
        posts.append(json.loads(request.content))
        return httpx.Response(200, json={"success": True, "orderID": order.external_id, "status": "matched"})

    # 合成签名人及 Safe 地址。SDK 全部网络请求限定到内存传输。
    http = httpx.Client(transport=httpx.MockTransport(transport))
    client = ManagedClobClient(http, host="https://offline.invalid", chain_id=137, key="1"*64,
                               signature_type=2, funder="0x"+"2"*40,
                               creds=ApiCreds("offline", "dGVzdA==", "test"))
    broker.exchange.client.return_value = sdk, client
    broker.exchange.legacy._balance_allowance_params.side_effect = (
        lambda _, asset, token_id=None: BalanceAllowanceParams(asset_type=asset, token_id=token_id)
    )
    if action == "MANUAL_SELL":
        position = dict(signal, qty=8_000_000, basis=2_000_000)
        quote = broker.preview_manual_sell(position)
        order, ctx = broker.prepare_manual_sell(position, quote)
    else:
        signal.update(side=action, price=int(Decimal(price) * 1_000_000))
        order, ctx = broker.prepare(signal, 10_000_000)
    expected_asset = ("COLLATERAL", None) if action == "BUY" else ("CONDITIONAL-V2", "123")
    assert assets and all(asset == expected_asset for asset in assets)
    assert posts == []
    assert ctx["protocol"] == ctx["info"]["protocol"] == "v2"
    assert ctx["info"]["domain_version"] == "3" and ctx["info"]["exchange"] == EXCHANGE_V3

    builder = ExchangeOrderBuilderV2(EXCHANGE_V3, 137, client.signer, domain_version="3")
    typed = builder.build_order_typed_data(order.signed)
    assert typed["domain"] == {"version": "3", "name": "Polymarket CTF Exchange",
                               "chainId": 137, "verifyingContract": EXCHANGE_V3}
    encoded = encode_typed_data(full_message=typed)
    assert "0x"+keccak(b"\x19"+encoded.version+encoded.header+encoded.body).hex() == order.external_id
    assert Account.recover_message(encoded, signature=order.signed.signature) == client.signer.address()
    broker.exchange.submit.side_effect = lambda prepared: ManagedExchange.submit(broker.exchange, prepared)
    assert broker.submit(order)["identity_mismatch"] is False
    assert len(posts) == 1 and posts[0]["orderType"] == "FAK" and posts[0]["postOnly"] is False
    payload = posts[0]["order"]
    assert payload["tokenId"] == "123" and payload["signature"] == order.signed.signature
    assert payload["side"] == ("BUY" if action == "BUY" else "SELL")
    assert payload["maker"] == "0x"+"2"*40 and int(payload["signatureType"]) == 2


@pytest.mark.parametrize("cause", ["missing-position", "wrong-outcome", "wrong-version", "wrong-book",
                                    "other-spender", "unaffordable", "slippage"])
def test_v2_rejects_unmatched_metadata_authority_or_limits(setup_broker, cause):
    broker, signal, gamma, meta, book, client = enable_v2(setup_broker)
    signal["price"] = 510_000
    if cause == "missing-position":
        gamma.pop("positionIds")
    elif cause == "wrong-outcome":
        gamma["positionIds"].reverse()
    elif cause == "wrong-version":
        meta["v"] = "v1"
    elif cause == "wrong-book":
        book.pop("version")
    elif cause == "other-spender":
        client.get_balance_allowance.return_value["allowances"] = {get_contract_config(137).exchange_v2: "5000000"}
    elif cause == "unaffordable":
        client.get_balance_allowance.return_value["balance"] = "400000"
    else:
        signal["price"] = 450_000
    with pytest.raises((CopyUnsupported, CopyWait)):
        broker.prepare(signal, 200_000, first_buy_cap_micro=8_000_000)
    client.create_market_order.assert_not_called()
    broker.exchange.submit.assert_not_called()


@pytest.mark.parametrize("cause", ["protocol", "exchange", "domain_version", "legacy-missing-domain"])
def test_copy_reconciliation_preserves_original_domain_including_legacy(setup_broker, cause):
    broker, signal, _, _, _, _ = enable_v2(setup_broker)
    signal["price"] = 510_000
    order, ctx = broker.prepare(signal, 10_000_000)
    row = {"token_id": "123", "external_id": order.external_id, "action": "BUY"}
    if cause == "legacy-missing-domain":
        ctx["protocol"] = "v1"
        for k in ("protocol", "exchange", "domain_version"):
            ctx["info"].pop(k)
        broker.reconcile(row, ctx)
        broker.exchange.reconcile.assert_called_once()
        return
    ctx["info"][cause] = {"protocol": "v1", "exchange": get_contract_config(137).exchange_v2,
                          "domain_version": "2"}[cause]
    with pytest.raises(ValueError):
        broker.reconcile(row, ctx)
    broker.exchange.reconcile.assert_not_called()
