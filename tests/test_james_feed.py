import json
from datetime import datetime, timezone

import pytest

from polybot2other import james_feed as feed
from polybot2other import james_paper as worker

COND = "0x" + "a" * 64
TX = "0x" + "b" * 64
S = 1_798_000_000


def row(at, side="BUY"):
    return dict(token_id="11", condition_id=COND, proxy_wallet=feed.WALLET, transaction_hash=TX,
                side=side, timestamp=at, size="6.75", price=".985", slug="event-option-a",
                event_slug="parent-event", title="Who wins?", outcome="A")


def gamma():
    return dict(slug="event-option-a", conditionId=COND, clobTokenIds='["11","22"]',
                outcomes='["A","B"]', events=[{"slug":"parent-event"}], question="Who wins?",
                endDate=datetime.fromtimestamp(S,timezone.utc).isoformat(), feesEnabled=False)


def clob():
    return {"c":COND, "ao":True, "t":[{"t":"11","o":"A"},{"t":"22","o":"B"}]}


def test_wallet_buys_and_sells_include_maker_and_conservative_dedup(monkeypatch):
    def response(_url, params):
        assert params["user"] == feed.WALLET and params["taker_only"] == "false"
        assert "side" not in params
        if "cursor" in params:
            return {"data":[row(S),row(S-2,"SELL")], "pagination":{"has_more":False}}
        return {"data":[row(S)], "pagination":{"has_more":True,"next_cursor":"next"}}
    monkeypatch.setattr(feed,"public_json",response)
    rows = feed.JamesFeed().trades(S-1)
    assert [r["side"] for r in rows] == ["BUY","SELL"]
    assert rows[0]["event_slug"] == "parent-event" and rows[0]["tx"] == TX
    with pytest.raises(ValueError):
        feed.trade_record({**row(S),"proxy_wallet":"0x"+"f"*40})


def test_identity_and_binary_fee_metadata(monkeypatch):
    f = feed.JamesFeed()
    g = gamma()
    m = feed.binary_market(g, g["slug"], COND, ["11"])
    assert m["event"] == "parent-event" and m["outcomes"] == ["A","B"]
    assert feed.fees(clob(),m,g) == (0,1)
    assert feed.fees({**clob(),"fd":{"r":.01,"e":1}},m,{**g,"feesEnabled":True}) == (.01,1)
    with pytest.raises(ValueError):
        feed.fees(clob(),m,{**g,"feesEnabled":True})
    with pytest.raises(ValueError):
        feed.binary_market({**g,"events":[]},g["slug"],COND,["11"])
    with pytest.raises(ValueError):
        feed.binary_market(g,g["slug"],COND,["33"])
    monkeypatch.setattr(feed,"public_json",lambda *a: {"proxyWallet":feed.WALLET,"name":"other"})
    with pytest.raises(ValueError):
        f.profile()


def test_confirmed_settlement_void_and_legacy_clob(monkeypatch):
    g = gamma()
    m = feed.binary_market(g,g["slug"],COND,["11"])
    g.update(closed=True,umaResolutionStatus="resolved",outcomePrices=["0","1"])
    assert feed.final_payouts(g,m) == {"11":0.,"22":1.}
    assert feed.final_payouts({**g,"outcomePrices":[.5,.5]},m) == {"11":.5,"22":.5}
    assert feed.final_payouts({**g,"closed":False},m) is None
    with pytest.raises(ValueError):
        feed.final_payouts({**g,"outcomes":["B","A"]},m)
    g["umaResolutionStatus"] = None
    tokens=[dict(token_id="11",outcome="A",price=0,winner=False),
            dict(token_id="22",outcome="B",price=1,winner=True)]
    def get(url):
        return g if url.startswith(feed.GAMMA) else {"closed":True,"condition_id":COND,"tokens":tokens}
    monkeypatch.setattr(feed,"public_json",get)
    assert feed.JamesFeed().resolve(m) == {"11":0.,"22":1.}
    tokens[1]["winner"] = False
    assert feed.JamesFeed().resolve(m) is None


def test_reference_closed_positions_are_complete_selected_price_bands(monkeypatch):
    base = {"proxy_wallet":feed.WALLET,"status":"CLOSED"}
    rows=[dict(base,token_id=str(i),avg_price=a,realized_pnl=p)
          for i,(a,p) in enumerate([(.848,25),(.97,-1.5),(1.0,0),(.999,5)])]
    def get(url,params):
        return {"data":rows[:2], "pagination":{"has_more":True,"next_cursor":"p2"}} if "cursor" not in params else {
            "data":rows[2:], "pagination":{"has_more":False}}
    monkeypatch.setattr(feed,"public_json",get)
    data=feed.JamesFeed().closed()
    assert [data[k] for k in ("total","wins","losses","flat","profits","loss_amount","net")] == [4,2,1,1,30,-1.5,28.5]
    assert [(b["id"],b["total"],b["net"]) for b in data["bands"]] == [
        ("80_97",1,25),("97_100",2,3.5),("other",1,0)]
    with pytest.raises(ValueError):
        feed.closed_summary([rows[0],rows[0]])


def test_source_history_is_not_seeded_into_paper_and_gaps_are_not_backfilled(tmp_path):
    class Ledger:
        events=[]
        def observe(self, rows, now):
            self.events.extend(rows)
    ledger=Ledger()
    w=worker.JamesWorker(ledger,feed.JamesFeed(),started_ms=S*1000+10)
    try:
        rows=[feed.trade_record(row(S+2)),feed.trade_record(row(S-10))]
        w.new_trades(rows,(S+3)*1000,(S+3)*1000)
        assert [r["at"] for r in ledger.events] == [S+2]
        assert len(w.source["history"]) == 2 and w.source["latest_trade_at"] == S+2
        w.new_trades([feed.trade_record(row(S+34))], (S+40)*1000,(S+40)*1000)
        assert len(ledger.events)==1 and w.health["gap_ms"] == (S+40)*1000
        w.new_trades([feed.trade_record(row(S+41))], (S+42)*1000,(S+42)*1000)
        assert ledger.events[-1]["observed_ms"]==(S+42)*1000
        path=tmp_path/"status.json"
        worker.publish(path,{"source":w.source,"strategy_id":worker.STRATEGY})
        ref=worker.saved_reference(path)
        assert "history" in ref and "wallet" not in ref
    finally:
        w.close()


def test_historical_stats_failure_does_not_stop_forward_paper(monkeypatch):
    from concurrent.futures import Future
    class Ledger:
        def set_health(self,d): pass
        def snapshot(self,now): return {"positions":[]}
    w=worker.JamesWorker(Ledger(),feed.JamesFeed(),started_ms=S*1000)
    monkeypatch.setattr(worker,"clock_ms",lambda:(S+4)*1000)
    try:
        w.verified=True
        w.health["activity_ms"]=(S+3)*1000
        err=Future(); err.set_exception(ValueError("historical archive unavailable"))
        w.running[("closed","")]=err
        s=w.snapshot()
        assert s["health"]["ok"] and not s["health"]["errors"]
        assert s["health"]["reference_errors"] and s["mode"] == "PAPER_ONLY"
    finally: w.close()
