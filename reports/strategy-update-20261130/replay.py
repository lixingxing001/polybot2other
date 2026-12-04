"""Reproduce both comparisons from frozen observations. Run with python3.11 replay.py."""
from collections import Counter
from contextlib import ExitStack, closing
from hashlib import sha256
from pathlib import Path
import gzip
import json
import sqlite3
import statistics
import sys
import tempfile
import types

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
from polybot2other.kelly_model import KellyModel, OFFICIAL_SOURCE
from polybot2other.kelly_price_control import PriceControl
from polybot2other.split_ledger import WalletFollowLedger, SCALE, wallet_flow
from replay_twap import BOOKS, book_from_row, load_events


def frozen(name):
    with gzip.open(HERE / (name + ".json.gz"), "rt") as f:
        return json.load(f)


def split_replay():
    raw = gzip.decompress((HERE / "original-split.py.gz").read_bytes())
    assert sha256(raw).hexdigest() == "20e077a8edb28226af50e0f0a1945764c7ca63fa40faa97d534543d02e1cc308"
    old = types.ModuleType("polybot2other.original_split")
    old.__package__ = "polybot2other"
    exec(compile(raw, "verified-original-split", "exec"), old.__dict__)
    markets, all_frames = load_events(BOOKS)
    window = {m["slug"]: m for m in frozen("wallet")}
    frames = [e for e in all_frames if e[2] in window]
    tape = {}
    for slug, market in window.items():
        assert all(market[k] == markets[slug][k] for k in ("condition","up","down","start","end"))
        tape[slug] = [{**r, "key": sha256(json.dumps(r, sort_keys=True).encode()).hexdigest()}
                      for r in market["tape"]]
    start = min(m["start"] for m in window.values()) * 1000
    stats = {"markets":len(window), "wallet_active":sum(bool(t) for t in tape.values()),
             "books":sum(kind == 0 for _, kind, _, _ in frames), "scenarios":[]}
    for delay in (3000, 8000):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            ledgers = [stack.enter_context(closing(cls(Path(tmp)/name,start_ms=start-300_001)))
                       for name,cls in (("old",old.WalletFollowLedger),("new",WalletFollowLedger))]
            for ledger in ledgers:
                ledger.set_paper_limit(10)
            for at, kind, slug, data in frames:
                if kind:
                    for ledger in ledgers:
                        ledger.settle(slug,data,at)
                    continue
                market = markets[slug]
                books = {market[side]:book_from_row(row) for side,row in zip(("up","down"),data[1],strict=True)}
                assert all(b["source_ms"] <= at and b["received_ms"] <= at for b in books.values())
                # No wallet receipt archive exists for these dates. Observe the then-published
                # tape on this frame and require a later fresh book, for both implementations.
                visible = [{**r,"observed_ms":at} for r in tape[slug] if r["at"]*1000+delay <= at]
                ledgers[0].process(market,books,[r for r in visible if r["side"]=="SELL"],at)
                ledgers[1].process(market,books,visible,at)
            for label,ledger in zip(("original","net_direction"),ledgers):
                snapshot = ledger.snapshot(frames[-1][0])
                a = snapshot["accounts"][0]
                assert not a["open_events"]
                stats["scenarios"].append(dict(rule=label, assumed_publication_delay_ms=delay,
                     fills=a["fills"],net=a["realized"],fees=a["fees"],ending_cash=a["cash"],
                     drawdown=a["settled_drawdown"],quote_check=snapshot.get("net_flow")))
    matched=[]
    legacy=frozen("old-orders")
    for market in legacy:
        f=wallet_flow(market,market["known"],market["at_ms"])
        # The archived fill certifies depth up to the original ceiling only.
        # Retain the identical fill only if every unit was allowed under both rules.
        if (f and not f["reason"] and f["side"]==market["side"] and f["quantity"]>=market["qty"]
                and f["anchor"]>=SCALE-market["leader_px"] and f["at"]==market["trigger_ms"]):
            matched.append(market)
    stats["original_75_same_fills"]={"all":len(legacy),"all_net":sum(r["pnl"] for r in legacy)/SCALE,
        "confirmed":len(matched),"confirmed_net":sum(r["pnl"] for r in matched)/SCALE}
    return stats


def kelly_replay():
    data=frozen("kelly")
    formal=data["formal"]
    by_round={r["round_id"]:r for r in formal}
    samples=[(r["decision_at"],r["label_observed_at"],r["quote_cost"],r["raw_score"],int(r["side"]==r["outcome"]))
             for r in formal if r["label_source"]==OFFICIAL_SOURCE and r["outcome"] in ("Up","Down")
             and r["ends_at"] <= r["label_observed_at"] and r["recorded_at"] <= r["label_observed_at"]]
    assert len(by_round)==len(formal)
    # Final third is untouched by fitting future labels. All prior training windows move forward.
    holdout=formal[len(formal)*2//3]["decision_at"]
    pred={}
    # Keep a read-only-equivalent copy of the source for the observer's normal capture path.
    source = sqlite3.connect(":memory:")
    with tempfile.TemporaryDirectory() as tmp:
        clock=[formal[0]["decision_at"]-1]
        timeline=[(r["recorded_at"],0,r) for r in formal]
        timeline += [(r["label_observed_at"],1,r) for r in formal
                     if r["label_source"]==OFFICIAL_SOURCE and r["outcome"] in ("Up","Down")]
        with closing(KellyModel(Path(tmp).resolve()/"replay.db",clock=lambda:clock[0])) as db:
            for clock[0], kind, r in sorted(timeline,key=lambda event:event[:2]):
                if kind:
                    db.resolve(r["round_id"],r["outcome"],clock[0])
                else:
                    row=db.observe(r["round_id"],r["side"],r["raw_score"],r["time_left"],r["decision_at"],
                                   r["ends_at"],r["quote_cost"],signal_family=r["signal_family"])
                    pred[r["round_id"]]=row["prediction"]
            db.conn.backup(source)
    pools={}
    for name,lo in (("all",0),("final_third",holdout)):
        items=[r for r in formal if r["decision_at"]>=lo and r["outcome"] and pred[r["round_id"]]["p_est"] is not None
               and json.loads(r["prediction_json"]).get("p_est") is not None]
        def brier(key):
            return statistics.mean((key(r)-int(r["side"]==r["outcome"]))**2 for r in items) if items else None
        pools[name]=dict(comparable=len(items),old_brier=brier(lambda r:json.loads(r["prediction_json"])["p_est"]),
           challenger_brier=brier(lambda r:pred[r["round_id"]]["price_estimate"]),raw_brier=brier(lambda r:r["raw_score"]),
           quote_brier=brier(lambda r:r["quote_cost"]),new_ready=sum(pred[r["round_id"]]["ready"] for r in items),
           original_ready=sum(json.loads(r["prediction_json"])["ready"] for r in items))

    # Use the observer's recorded first order, canonical matching and independent V2 cash.
    # Warm the model on preceding labels. At each cutoff settle only already-published results.
    orders={r["round_id"]:r for r in data["orders"]}
    comparison={}
    for name,lo in (("all",0),("final_third",holdout)):
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory=sqlite3.Row
            control=PriceControl(db,source,lo)
            events=[]
            for r in formal:
                rid=r["round_id"]
                if r["decision_at"]<lo:
                    continue
                events.append((r["decision_at"],0,rid))
                order=orders.get(rid)
                if order:
                    events.append((order["submitted"],1,rid))
                    if order["arrival_book"]:
                        events.append((json.loads(order["arrival_book"])["received_ms"]/1000,2,rid))
                    else:
                        events.append((order["deadline"],3,rid))
                if r["label_source"]==OFFICIAL_SOURCE:
                    events.append((r["label_observed_at"],4,rid))
            counts=Counter()
            for at,kind,rid in sorted(events):
                r=by_round[rid]
                if kind==0:
                    budget=round(json.loads(orders[rid]["terms"])["amount"]*1e6) if rid in orders else 10_000_000
                    control.capture({**r,"provenance_json":json.dumps({"signal":{"confidence":r["raw_score"]}})},budget,at)
                    p=json.loads(db.execute("SELECT prediction FROM price_control WHERE round_id=?",(rid,)).fetchone()[0])
                    counts["assessed"]+=1
                    counts["validated"]+=p["ready"]
                elif kind==1:
                    o=orders[rid]
                    control.submit(rid,json.loads(o["terms"]),json.loads(o["submission_book"]),.02,at)
                elif kind==2:
                    order=orders[rid]
                    book=json.loads(order["arrival_book"])
                    assert order["due"] <= at <= order["deadline"] and at < r["ends_at"]
                    control.match(rid,book)
                elif kind==3:
                    control.close_observation(rid,"NO_EVIDENCE","历史委托没有到达盘口")
                else:
                    control.settle(rid,at,r["side"]==r["outcome"])
            summary=db.execute("""SELECT count(*) FILTER(WHERE qty>0),count(settled),
                coalesce(sum(payout-cost) FILTER(WHERE settled IS NOT NULL),0)/1e6 FROM price_control""").fetchone()
            originals=[r for r in data["obs"] if r["settled"] and by_round[r["round_id"]]["decision_at"]>=lo]
            comparison[name]={**counts,"fills":summary[0],"settled":summary[1],"net":summary[2],
                "raw_all_attempts_settled":len(originals),"raw_all_attempts_net":sum(r["payout"]-r["cost"] for r in originals)/1e6}
    source.close()
    return {"candidates":len(formal),"labeled":len(samples),"first_decision":formal[0]["decision_at"],
            "last_decision":formal[-1]["decision_at"],"holdout_start":holdout,"formal":pools,"observer":comparison}


if __name__ == "__main__":
    results={"split":split_replay(),"kelly":kelly_replay()}
    print(json.dumps(results,indent=2,ensure_ascii=False))
