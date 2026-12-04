"""Research-only BTC 5m limit-wait taker replay. See protocol.md. No network access."""
import argparse
import csv
import hashlib
import json
import math
import sys
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
from replay_twap import BOOKS, FLAGS, SPOT, load_events, load_spot, local_time
from polybot2other.copy_ledger import LOT, affordable
from polybot2other.copy_market import fee_for
from polybot2other.tail_market import SCALE, cost, units
from polybot2other.twap_feed import forecast, MINUTE, SIGMA_CHANGES

FEE = (Decimal(".05"), 1)
CONFIGS = {"M1": (30, 90, "bid"), "M2": (15, 60, "mid"), "M3": (15, 35, "mid")}
SCENARIOS = {"base": (1000, 1, 1), "stress": (6000, 2, 4)}
PERIODS = {"train": ("2026-11-24", "2026-11-26"), "test": ("2026-11-27", "2026-11-28")}
SIDES = ("Up", "Down")
INITIAL = 1000 * SCALE
CAP = 10 * SCALE


def frames(window):
    meta, events = load_events(BOOKS)
    times, ticks = load_spot(SPOT, FLAGS)
    lowday, highday = PERIODS[window]
    data = []
    for at, kind, slug, payload in events:
        m = meta[slug]
        day = local_time(m["start"] * 1000)[:10]
        if not lowday <= day <= highday:
            continue
        if kind:
            # Never let a resolution first observed in the test window influence selection.
            if window == "train" and local_time(at)[:10] > highday:
                continue
            data.append((at, slug, day, -1, payload, None))
            continue
        left = (m["end"] * 1000 - at) / 1000
        if not 0 < left <= 90:
            continue
        target, pair = payload
        valid = True
        rendered = []
        for bid, bids, ask, asks, minimum, source, received, tick in pair:
            if not (0 < bid < ask < 1 and bids > 0 and asks > 0 and float(minimum) > 0 and float(tick) > 0
                    and at - 3000 <= source <= at and at - 3000 <= received <= at and source-received <= 500):
                valid = False
                break
            rendered.append((units(bid), units(bids), units(ask), units(asks), units(minimum), source, received, units(tick)))
        p = None
        if valid:
            lo = bisect_left(times, at - (SIGMA_CHANGES + 1) * MINUTE - 8000)
            hi = bisect_right(times, at)
            p = forecast(target, m["end"], at, ticks[lo:hi]).get("p_up")
        data.append((at, slug, day, left, (units(p), SCALE-units(p)) if p is not None else None, rendered))
    return data


def run(data, rule, early_sell, scenario):
    start_left, end_left, placement = CONFIGS[rule]
    delay, needed, depth_divisor = SCENARIOS[scenario]
    cash = INITIAL
    holdings, pending = {}, {}
    tried_buy, tried_sell = set(), set()
    log = []
    daily = defaultdict(Counter)
    peak = realized = drawdown = 0

    def record(day, slug, at, action, side, qty, price, gross, fee, pnl, signal, source):
        nonlocal realized, peak, drawdown
        d = daily[day]
        d[action] += 1
        d["fees"] += fee
        d["pnl"] += pnl
        realized += pnl
        peak = max(peak, realized)
        drawdown = max(drawdown, peak-realized)
        log.append(dict(day=day, slug=slug, at_ms=at, action=action, side=SIDES[side], qty=qty/SCALE,
                        price=price/SCALE, gross=gross/SCALE, fee=fee/SCALE, pnl=pnl/SCALE,
                        intent_ms=signal, book_source_ms=source))

    for at, slug, day, left, probs, books in data:
        if left == -1:
            if slug in holdings:
                side, qty, basis = holdings.pop(slug)
                payout = SCALE//2 if probs == "Void" else SCALE if SIDES[side] == probs else 0
                gross = qty*payout//SCALE
                cash += gross
                record(day, slug, at, "SETTLE", side, qty, payout, gross, 0, gross-basis, None, None)
            pending.pop(slug, None)
            continue
        order = pending.get(slug)
        if order and at > order["at"] + 15000:
            del pending[slug]
            order = None
        if probs is None:
            if order: order["count"] = 0
            continue
        if order:
            s = order["side"]
            bid, bidqty, ask, askqty, minimum, src, received, _ = books[s]
            if min(src, received) < order["at"] + delay or src <= order["source"]:
                continue
            if src <= order["last"]:
                continue
            order["last"] = src
            buy = order["buy"]
            price = ask if buy else bid
            available = askqty if buy else bidqty
            qty = min(available//depth_divisor//LOT*LOT, order["qty"])
            if buy:
                qty = min(qty, affordable(min(cash,CAP), price, FEE))
            gross = cost(price,qty) if buy else price*qty//SCALE
            fee = fee_for(qty,price,FEE)
            cross = ask < order["limit"] if buy else bid > order["limit"]
            good = ((probs[s]>=650000 and gross>=SCALE and (gross+fee)*SCALE <= (probs[s]-50000)*qty)
                    if buy else (gross-fee)*SCALE >= (probs[s]+20000)*qty)
            if not (cross and good and qty >= minimum):
                order["count"]=0
                continue
            order["count"] = order["count"] + 1 if at - order["last_cross"] <= 8000 else 1
            order["last_cross"] = at
            if order["count"] < needed: continue
            if buy:
                spent = gross+fee
                holdings[slug] = [s,qty,spent]
                cash -= spent
                pnl = 0
            else:
                _, old_qty, old_basis = holdings[slug]
                released = old_basis*qty//old_qty
                holdings[slug] = [s,old_qty-qty,old_basis-released]
                if qty==old_qty: del holdings[slug]
                cash += gross-fee
                pnl = gross-fee-released
            record(day, slug, at, "BUY" if buy else "SELL", s, qty, price, gross, fee,
                   pnl, order["at"], src)
            del pending[slug]
            continue

        if slug in holdings and early_sell and slug not in tried_sell:
            side, qty, basis = holdings[slug]
            bid, bidqty, ask, _, minimum, source, _, tick = books[side]
            probe = min(qty,bidqty)
            if probe < minimum or (bid*probe//SCALE-fee_for(probe,bid,FEE))*SCALE < (probs[side]+20000)*probe:
                continue
            buy, limit = False, ask
            tried_sell.add(slug)
        elif slug not in tried_buy and start_left <= left <= end_left:
            side = 0 if probs[0] >= probs[1] else 1
            if probs[side] < 650000: continue
            bid, _, ask, _, minimum, source, _, tick = books[side]
            limit = bid if placement=="bid" else min(ask-tick,(bid+ask)//(2*tick)*tick)
            if limit<=0:continue
            qty = affordable(min(CAP,cash),limit,FEE)
            if qty < minimum or (cost(limit,qty)+fee_for(qty,limit,FEE))*SCALE > (probs[side]-50000)*qty:
                continue
            buy = True
            tried_buy.add(slug)
        else:
            continue
        daily[day]["buy_intents" if buy else "sell_intents"] += 1
        pending[slug] = dict(buy=buy, side=side, qty=qty, limit=limit, at=at, source=source,
                             last=source, count=0, last_cross=0)

    outstanding = sum(h[2] for h in holdings.values())
    assert cash+outstanding==INITIAL+realized
    return dict(rule=rule,early_sell=early_sell,scenario=scenario,entries=len([e for e in log if e["action"]=="BUY"]),
                early_exits=sum(e["action"]=="SELL" for e in log),realized=realized/SCALE,
                fees=sum(e["fee"] for e in log),drawdown=drawdown/SCALE,cash=cash/SCALE,
                open_positions=len(holdings),open_cost=outstanding/SCALE,signals=len(tried_buy),
                daily={k:{**v,"fees":v["fees"]/SCALE,"pnl":v["pnl"]/SCALE} for k,v in sorted(daily.items())}),log


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=PERIODS)
    phase=parser.parse_args().phase
    data=frames(phase)
    if phase=="train":rules=[(r,ex) for r in CONFIGS for ex in (False,True)]
    else:
        lock=json.loads((HERE/"frozen.json").read_text())
        rules=[(lock["rule"],lock["early_sell"])]
    results=[];pairs=[]
    for r,ex in rules:
        base=None
        for scenario in SCENARIOS:
            result,log=run(data,r,ex,scenario)
            if phase=="test" and log:
                with (HERE/(scenario+"-test-fills.csv")).open("w",newline="") as f:
                    out=csv.DictWriter(f,fieldnames=list(log[0]));out.writeheader();out.writerows(log)
            results.append(result)
            if scenario=="base":base=result
        stress=result
        qualifies=base["entries"]>=30 and all(x["realized"]>0 and all(d["pnl"]>=0 for d in x["daily"].values())
                                               for x in (base,stress))
        pairs.append((qualifies,min(base["realized"],stress["realized"]),r,ex))
    summary=dict(window=PERIODS[phase],input_sha256={f.name:hashlib.sha256(f.read_bytes()).hexdigest() for f in (BOOKS,SPOT,FLAGS)},
                 quote_frames=sum(e[3]>=0 for e in data),model_frames=sum(e[3]>=0 and e[4] is not None for e in data),
                 series=results)
    (HERE/(phase+".json")).write_text(json.dumps(summary,ensure_ascii=False,indent=2)+"\n")
    for x in results:print(x["rule"],x["early_sell"],x["scenario"],x["entries"],round(x["realized"],2),round(x["drawdown"],2),flush=True)
    if phase=="train":
        ok,score,r,ex=max(pairs, key=lambda row: row[:2])
        frozen=dict(rule=r,early_sell=ex,eligible=ok,development_score=score,
                    research_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
        (HERE/"frozen.json").write_text(json.dumps(frozen,indent=2)+"\n")
        print("frozen",frozen)
if __name__=="__main__":main()
