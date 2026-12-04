"""Isolated wallet, synthetic receipts and local SDK signing only."""
from types import SimpleNamespace
from unittest.mock import Mock
import time

import pytest
import test_managed_live as wallet_fakes
import test_managed_live_receipts as receipts
from polybot2other.managed_live_client import ManagedExchange
from polybot2other.managed_live_receipts import ReceiptPending, order_receipt_amounts
from polybot2other.managed_live_store import TAIL_LIVE
from polybot2other.models import MarketRound
from polybot2other.tail_market import SCALE


@pytest.fixture
def rig(monkeypatch):
    case = wallet_fakes.ManagedLiveTests()
    case.setUp()
    try:
        m, e, store = case.manager, case.exchange, case.store
        cut = int(time.time()) + 10
        clock = [cut - 2]
        monkeypatch.setattr(time, "time", lambda: clock[0])
        p = dict(day="2026-11-26", cut=cut, end=cut+86400, event="daily-event")
        feed = Mock()
        bid = [.05]
        def book(desc, *, live_info=None):
            return {"bids":[(round(bid[0]*SCALE), 200*SCALE)], "asks":[(round((bid[0]+.01)*SCALE), 200*SCALE)],
                    "source_ms":time.time()*1000-100, "received_ms":int(time.time()*1000),
                    "tick":10000, "minimum":5*SCALE, "hash":"book"}
        feed.book.side_effect = book
        m.tail.feed = feed
        normal_info = e.market_info
        e.market_info = lambda market, force=False: {**normal_info(market, force), "taker_only":True}
        e.cancel_passive_buy = Mock()
        market = MarketRound("legacy-tail", "BTC", cut, p["end"], 60000, condition_id="0xa",
                             up_token="456", down_token="123", slug="legacy-tail")
        def seed_order(mode="hold", state="PENDING"):
            # Represents a passive buy already submitted by the retired strategy.
            store.save_market(market)
            now = clock[0]
            with store.conn:
                store.conn.execute("""INSERT INTO orders(id,external_id,strategy_id,round_id,token_id,outcome,
                    action,requested_cash,requested_shares,limit_price,state,created_at,updated_at,submitted_at)
                    VALUES('legacy','old-hash',?,?,'123','No','BUY',5,100,.05,?,?,?,?)""",
                    (TAIL_LIVE, market.round_id, state, now, now, now))
                store.conn.execute("INSERT INTO tail_live_days VALUES(?,?,?,?,?,?)",
                    (p["day"],now,mode,'legacy', 'legacy',int(now)+900))
            return store.order("legacy")
        def fill(order, shares, price, fee=0, terminal=True):
            store.apply_confirmed_fill(order["id"], "test-" + str(shares), shares, price, fee, "fake", notional=round(shares*price,6))
            if terminal: store.set_order_state(order["id"], "FILLED")
        yield SimpleNamespace(m=m,e=e,store=store,clock=clock,p=p,feed=feed,bid=bid,
                              market=market,seed=seed_order,fill=fill)
    finally:
        case.doCleanups()


def test_stale_enabled_config_cannot_open_new_tail_order(rig):
    r = rig
    r.store.update_config({"enabled":True})
    with r.store.conn:
        r.store.conn.execute("UPDATE tail_live_config SET enabled=1")
    assert not r.m.tail.needs_cleanup()
    r.m.tail.run()
    r.m.tail.tick()
    with pytest.raises(ValueError, match="禁止新开仓"):
        r.store.prepare_order("new-hash", TAIL_LIVE, r.market, "123", "No", "BUY", .05, cash=5, shares=100)
    assert not r.e.prepared and not r.e.submitted and not r.feed.mock_calls


def test_retired_hold_position_settles_only_from_official_tokens(rig):
    r = rig
    order = r.seed()
    assert r.m.tail.needs_cleanup() and r.store.reserved_cash() == 5
    r.fill(order,40,.05)
    r.bid[0]=.5
    r.m.tail.tick()
    assert not r.e.submitted and r.m.tail.needs_cleanup()
    r.clock[0] = r.p["end"]+5
    pos, = r.store.positions(TAIL_LIVE)
    r.feed.resolution.return_value={"payout":500000,"token":"999","condition":"0xa","source":"Gamma","official_status":"resolved"}
    with pytest.raises(ValueError,match="结算"): r.m.tail.manage_position(pos)
    r.feed.resolution.return_value["token"]="123"
    r.m.tail.manage_position(pos); r.m.tail.manage_position(pos)
    settled = r.store.position(pos["id"])
    assert (settled["claim_due"],settled["realized_pnl"],settled["resolved_outcome"]) == (20,18,"Split")


def test_hold_vs_recover_partial_sales_only_collect_confirmed_net_once(rig):
    r=rig
    order = r.seed("recover")
    r.fill(order,100,.05)
    r.store.update_config({"enabled":False})
    r.bid[0] = .11
    r.m.tail.tick()
    assert not r.e.submitted
    r.clock[0] += 2
    r.m.tail.tick()
    sale, = r.store.active_orders(TAIL_LIVE)
    assert sale["action"]=="SELL" and 45 < sale["requested_shares"] < 50
    r.fill(sale,20,.11,.13)
    r.clock[0] += 31
    r.m.tail.tick(); r.clock[0]+=2; r.m.tail.tick()
    sale2,=r.store.active_orders(TAIL_LIVE)
    assert 26 < sale2["requested_shares"] < 30
    r.fill(sale2,sale2["requested_shares"],.11,.15)
    r.clock[0] += 60
    r.m.tail.tick();r.clock[0] += 2;r.m.tail.tick()
    assert len(r.e.submitted)==2 and r.store.positions(TAIL_LIVE)[0]["remaining_shares"] > 50


def test_off_latched_and_unknown_result_not_reposted(rig):
    r=rig
    order = r.seed(state="UNKNOWN")
    r.m.tail.tick()
    r.e.cancel_passive_buy.assert_called_once()
    assert not r.e.submitted and r.store.reserved_cash()==5
    r.e.responses[order["external_id"]]=dict(fills=[],terminal=False,no_fill=False,status="LIVE",pending_reason="resting",
        evidence={"order":"found","trades":"checked","pending_trades":False})
    r.m.reconcile()
    assert r.store.order(order["id"])["state"]=="PENDING"
    assert r.m._access_block(require_wallet=True) is None
    r.e.responses[order["external_id"]]=dict(fills=[],terminal=True,no_fill=True,status="CANCELED",evidence={"trades":"checked"})
    r.m.reconcile()
    assert r.store.order(order["id"])["state"]=="CANCELED"
    assert r.store.reserved_cash(r.clock[0]+1)==0 and not r.m.tail.needs_cleanup()


def test_prepared_signed_gtd_v2_is_post_only_and_within_cap(monkeypatch):
    from eth_account import Account
    from py_clob_client_v2.client import ClobClient
    from py_clob_client_v2.clob_types import OrderType, PartialCreateOrderOptions
    from py_clob_client_v2.order_builder.constants import BUY
    # Only ephemeral test keys. All SDK reads/writes are replaced in this test.
    client=ClobClient(host="http://127.0.0.1:1",chain_id=137,key=Account.create().key.hex())
    monkeypatch.setattr(client,"get_tick_size",lambda _: "0.01")
    monkeypatch.setattr(client,"_ClobClient__resolve_version",lambda:2)
    client.post_order=Mock(return_value={"success":True,"status":"live"})
    ex=object.__new__(ManagedExchange)
    ex.settings=SimpleNamespace(live_trading_runtime_enabled=True)
    ex.legacy=SimpleNamespace(readiness_errors=lambda:[])
    ex.client=lambda: ({"Side":SimpleNamespace(BUY=BUY),"OrderType":OrderType,"PartialCreateOrderOptions":PartialCreateOrderOptions},client)
    expiry=int(time.time())+900
    market=SimpleNamespace(down_token="123",ends_at=expiry+100)
    for px,qty in ((.03,166.66),(.05,100),(.07,71.42)):
        signed=ex.prepare_passive_buy(market,qty,px,expiry,5,{"neg_risk":False,"tick_size":"0.01"})
        assert signed.post_only and len(signed.external_id)==66 and int(signed.signed.expiration)==expiry
        ex.submit(signed)
        client.post_order.assert_called_with(signed.signed,OrderType.GTD,post_only=True)
    with pytest.raises(ValueError):
        ex.prepare_passive_buy(market,300,.05,expiry,5,{"neg_risk":False,"tick_size":"0.01"})


def test_maker_gets_only_own_leg_and_matching_counterparty_receipt():
    h=receipts
    counterparty="0x"+"be"*20
    taker=h.event(index=5,order_hash=h.TX2,owner=counterparty)
    maker=h.event(index=4)
    maker["topics"][3]=h.address_topic(counterparty)
    kw=dict(tx_hash=h.TX,order_hash=h.ORDER,owner=h.OWNER,exchange=h.EXCHANGE,side="BUY",token_id=h.TOKEN,maker_takers={h.TX2})
    fill,_=order_receipt_amounts(h.receipt(taker,maker),**kw)
    assert fill["shares"]==1398
    with pytest.raises(ReceiptPending):order_receipt_amounts(h.receipt(maker),**kw)
    with pytest.raises(ValueError): order_receipt_amounts(h.receipt(taker,{**maker,"topics":[*maker["topics"][:3],h.address_topic(h.EXCHANGE)]}),**kw)
    row=dict(asset_id="other",side="SELL",market="c",id="trade1",taker_order_id=h.TX2,size="100",
             maker_orders=[{"order_id":h.ORDER,"side":"BUY","asset_id":h.TOKEN,"matched_amount":"20"}])
    leg=ManagedExchange._maker_leg(row,{"token_id":h.TOKEN,"action":"BUY"},SimpleNamespace(condition_id="c"),h.ORDER)
    assert leg["size"]=="20" and leg["maker_taker_hash"]==h.TX2 and leg["asset_id"]==h.TOKEN
    assert ManagedExchange._maker_leg(row,{},None,"unrelated") is None


def test_maker_partial_then_expiry_reconciles_from_chain_with_no_side_on_optional_api_leg(monkeypatch):
    from py_clob_client_v2.clob_types import TradeParams
    h=receipts
    party="0x"+"de"*20
    maker=h.event(index=3,shares=20000000,notional=1000000,fee=0)
    maker["topics"][3]=h.address_topic(party)
    taker=h.event(index=7,order_hash=h.TX2,owner=party)
    raw=dict(id=h.ORDER,status="LIVE",size_matched="20",market="c",asset_id=h.TOKEN,side="BUY",associate_trades=["t1"])
    trade=dict(asset_id="other",side="SELL",market="c",id="t1",taker_order_id=h.TX2,size="200",status="CONFIRMED",
               transaction_hash=h.TX,maker_orders=[{"order_id":h.ORDER,"asset_id":h.TOKEN,"matched_amount":"20"}])
    client=Mock()
    client.get_order.return_value=raw
    client.get_trades.return_value=[trade]
    ex=object.__new__(ManagedExchange)
    ex.settings=SimpleNamespace(live_trading_chain_id=137)
    ex.client=lambda:({"TradeParams":TradeParams},client)
    ex.http=Mock()
    monkeypatch.setenv("POLYBOT2OTHER_LIVE_FUNDER_ADDRESS",h.OWNER)
    monkeypatch.setattr("polybot2other.managed_live_receipts.read_polygon_receipt", lambda http,tx:h.receipt(maker,taker))
    order=dict(strategy_id=TAIL_LIVE,action="BUY",external_id=h.ORDER,token_id=h.TOKEN,created_at=time.time())
    def reconcile():return ex.reconcile(order,SimpleNamespace(condition_id="c"),dict(neg_risk=False))
    live=reconcile()
    assert not live["terminal"] and live["fills"][0]["shares"]==20 and live["fills"][0]["notional"]==1
    assert client.get_trades.call_args.args[0].asset_id is None
    raw["status"]="CANCELED"
    done=reconcile()
    assert done["terminal"] and not done["no_fill"]
    raw["associate_trades"].append("still-pending")
    assert not reconcile()["terminal"]


def test_post_only_market_moved_is_a_rejection_but_ambiguous_ack_keeps_reservation():
    result=ManagedExchange._definite_rejection({"error":"post-only order crosses book"},400,passive=True)
    assert result["rejected"] and result["error_code"]=="POST_ONLY_REJECTED"
    uncertain={"success":True,"orderID":"0x"+"a"*64,"error":"post-only order crosses book"}
    assert ManagedExchange._definite_rejection(uncertain,400,passive=True) is None
