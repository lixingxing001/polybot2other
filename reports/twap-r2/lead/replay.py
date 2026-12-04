"""Research execution uses the production paper ledger; no live service connection."""
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from contextlib import closing
import csv
import gzip
import hashlib
import json
import math
from pathlib import Path
import sys

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[2]
sys.path[:0]=[str(ROOT/"src"),str(ROOT/"scripts")]
from replay_twap import BOOKS,SPOT,FLAGS,load_events,load_spot,local_time,book_from_row
from polybot2other import twap_ledger as engine
from polybot2other.twap_feed import forecast,MINUTE,SIGMA_CHANGES

RULES={"L1":(120,0),"L2":(60,0),"L3":(120,.5)}
SCENARIOS={"base":(500,1000,1),"stress":(1500,6000,4)}
WINDOWS={"train":("2026-11-24","2026-11-26"),"test":("2026-11-27","2026-11-28")}


def close_correction(prices, at_ms, as_of, lag):
    # csv keys are second OPEN times. Only the previous fully CLOSED bar is knowable.
    latest=math.floor((at_ms-lag)/1000)-1
    base=math.floor(as_of/1000)-1
    if latest<=base or latest not in prices or base not in prices:return 0.
    return prices[latest]/prices[base]-1


def prepare(window):
    book_ms=Counter()
    raw=ROOT/"reports/strategy-backtest-20261128/btc/prices.jsonl.gz"
    with gzip.open(raw,"rt") as f:
        for line in f:
            row=json.loads(line)
            if row[0]!="p":continue
            book_ms["total"]+=1
            for e,s in row[3].get("multi_context",{}).get("sources",{}).items():
                if s.get("ready"):book_ms[e]+=1
    prices={}
    with gzip.open(HERE/"binance.csv.gz","rt") as f:
        for s,p in csv.reader(f):prices[int(s)]=float(p)
    markets,events=load_events(BOOKS)
    times,ticks=load_spot(SPOT,FLAGS)
    low,high=WINDOWS[window]
    output=[]
    for at,kind,slug,value in events:
        m=markets[slug]; day=local_time(m["start"]*1000)[:10]
        if not low<=day<=high:continue
        if kind:
            if window=="train" and local_time(at)[:10]>high:continue
            output.append((at,m,day,None,value,None,None));continue
        left=m["end"]-at/1000
        if not 0<left<=120:continue
        target,pair=value
        books={m[s]:book_from_row(row) for s,row in zip(("up","down"),pair)}
        q=(pair[0][0]+pair[0][2]+2-pair[1][0]-pair[1][2])/4
        lo=bisect_left(times,at-(SIGMA_CHANGES+1)*MINUTE-8000);hi=bisect_right(times,at)
        model=forecast(target,m["end"],at,ticks[lo:hi])
        if "p_up" in model:
            for label,(lag,_,_) in SCENARIOS.items():
                move=close_correction(prices,at,model["as_of_ms"],lag)
                delta=model["spot"]*move*min(1.,model["tau_minutes"])
                z=(model["projected_final_twap"]+delta-target)/model["remaining_sigma_dollars"]
                model[label]=.5*math.erfc(-z/math.sqrt(2))
        output.append((at,m,day,left,model,books,q))
    return output,book_ms


def simulate(events,rule,scenario,control=False):
    _,delay,div=SCENARIOS[scenario]
    maxleft,shrink=RULES[rule]
    engine.CONFIRM_MS=delay; engine.ENTRY_EDGE=60_000
    funnel=Counter();market_days={};r1p=None
    with closing(engine.TwapLedger(":memory:")) as db:
        for at,m,day,left,model,raw,q in events:
            slug=m["slug"];market_days[slug]=day
            if left is None:
                db.settle(m,model,at)
                continue
            state=db.db.execute("SELECT shares,side,pending FROM rounds WHERE slug=?",(slug,)).fetchone()
            holding=bool(state and state["shares"])
            if state and state["side"] and not holding:continue
            pending=json.loads(state["pending"]) if state and state["pending"] else None
            if pending and at-pending["at"]>engine.INTENT_TTL_MS: pending=None
            if (left>maxleft or left<15) and not holding and not pending:continue
            books=raw if div==1 else {token:{**b, "asks":[(p,v/div) for p,v in b["asks"]],
                "bids":[(p,v/div) for p,v in b["bids"]]} for token,b in raw.items()}
            p=model.get("p_up")
            ready=False
            if p is not None:
                base=(1-shrink)*p+shrink*q
                fair=base if control else (1-shrink)*model[scenario]+shrink*q
                r1p={"p_up":fair,"as_of_ms":model["as_of_ms"]}
                ready=holding
                if not holding:
                    norm={s:engine._book(books[m[s.lower()]],at) for s in engine.SIDES}
                    if all(norm.values()):
                        per_side={s:engine.sweep(norm[s],s,engine.units(fair if s=="Up" else 1-fair),
                                                True,engine.ROUND_CAP) for s in engine.SIDES}
                        picks=[x for x in per_side.values() if x]
                        if picks:
                            best=max(picks,key=lambda x:x.edge).side
                            b=norm[best];bid=b["bids"][0][0];ask=b["asks"][0][0]
                            uplift=fair-base if best=="Up" else base-fair
                            ready=(pending and pending["side"]==best) or (
                              15<=left<=maxleft and 120000<=ask<=880000 and ask-bid<=40000 and
                              (control or uplift>=.005))
                            if ready and not pending:funnel["qualified_frames"]+=1
            if not ready:
                if not pending and not holding:continue
                r1p={"reason":"缺乏可用领先价或原方向净优势"}
            db.observe(m,books,r1p,at)
        rows=[dict(r) for r in db.db.execute("SELECT * FROM trades ORDER BY at_ms,id")]
        intents=db.db.execute("SELECT count(*) FROM rounds").fetchone()[0]
        acc=db.snapshot(events[-1][0])["account"]
    daily=defaultdict(Counter);peak=realized=dd=0
    for r in rows:
        day=daily[market_days[r["slug"]]]
        day["pnl"]+=(r["pnl"] or 0)/engine.SCALE
        day["buys"]+=int(r["action"]=="BUY")
        realized+=(r["pnl"] or 0)/engine.SCALE;peak=max(peak,realized);dd=max(dd,peak-realized)
    assert abs(acc["cash"]+acc["basis"]-acc["initial"]-realized)<1e-5
    return dict(rule=rule,scenario=scenario,control=control,markets_with_intents=intents,entries=acc["entries"],
        early_exits=acc["early_exits"],settled=acc["settlements"],cash=acc["cash"],open_cost=acc["basis"],
        fees=acc["fees"],realized=acc["realized"],max_realized_drawdown=dd,daily=daily),rows


def main():
    parser=argparse.ArgumentParser();parser.add_argument("window",choices=WINDOWS);args=parser.parse_args()
    window=args.window;spec=HERE/"frozen.json"
    if window=="test":
        locked=json.loads(spec.read_bytes())
        assert locked["replay_sha256"]==hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        rules=[locked["rule"]]
    else:rules=list(RULES)
    events,coverage=prepare(window)
    values=[];scores=[]
    for r in rules:
        profile={}
        for control in (False,True):
            for scenario in SCENARIOS:
                v,rows=simulate(events,r,scenario,control)
                values.append(v)
                if not control:profile[scenario]=v
                print(r,control,scenario,v["entries"],round(v["realized"],2),round(v["max_realized_drawdown"],2),flush=True)
                if window=="test" and rows:
                    with (HERE/(("control-" if control else "lead-")+scenario+"-test.csv")).open("w",newline="") as f:
                        writer=csv.DictWriter(f,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
        b,s=profile["base"],profile["stress"]
        ok=(b["entries"]>=30 and s["entries"]>=10 and min(b["realized"],s["realized"])>0 and
            b["open_cost"]==s["open_cost"]==0)
        scores.append((ok,b["entries"]>0,min(b["realized"],s["realized"]),r))
    if window=="train":
        qualified,_,score,r=max(scores,key=lambda s:s[:3])
        spec.write_text(json.dumps(dict(rule=r,eligible=qualified,dev_score=score,
           replay_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()),indent=2)+"\n")
        print("frozen",r,qualified,score)
    (HERE/(window+".json")).write_text(json.dumps(dict(window=WINDOWS[window],prices_coverage=coverage,
        modeled_frames=sum(e[3] is not None and "p_up" in e[4] for e in events),
        quote_frames=sum(e[3] is not None for e in events),results=values,
        input_sha256={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in [BOOKS,SPOT,FLAGS,HERE/"binance.csv.gz"]}),indent=2)+"\n")
if __name__=="__main__":main()
