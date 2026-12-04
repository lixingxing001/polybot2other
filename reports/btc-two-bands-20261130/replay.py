"""Replay two BTC price bands, synchronizing reservations, fills and official payouts by time."""

import argparse
from collections import Counter, defaultdict
from decimal import Decimal, ROUND_DOWN
import gzip
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "src"))
from polybot2other.copy_ledger import LOT, affordable
from polybot2other.copy_market import fee_for
from polybot2other.tail_market import SCALE, cost, units

BANDS = {"tail": (100, 200), "regular": (3300, 4300)}


def summarize(rows):
    pnl = high = dd = 0
    settled = defaultdict(int)
    for row in rows:
        settled[row["settled_at"]] += row["net"]
    for at in sorted(settled):
        pnl += settled[at]
        high = max(high, pnl)
        dd = max(dd, high - pnl)
    # Return on paid debit, including fee, across all filled positions.
    debit = sum(r["debit"] for r in rows)
    shares = sum(r["qty"] for r in rows)
    return dict(fills=len(rows), wins=sum(r["won"] for r in rows), markets=len({r["slug"] for r in rows}),
                fee=round(sum(r["fee"] for r in rows)/SCALE, 5), debit=round(debit/SCALE, 5),
                net=round(pnl/SCALE, 5), settled_drawdown=round(dd/SCALE, 5),
                avg_paid_per_share=round(debit/shares, 6) if shares else None,
                winning_share_fraction=round(sum(r["qty"] for r in rows if r["won"])/shares,6) if shares else None,
                roi_on_turnover=round(pnl/debit, 6) if debit else None)


def market_events(m, band, mode, delay):
    touch = m["touches"][band]
    if touch.get("ambiguous"):
        return None
    signal, rows = touch["signal"], touch["events"]
    sent, source, side, _, ask, _, bid = signal
    assert source <= sent < m["end"]*1000 and BANDS[band][0] <= ask <= BANDS[band][1]
    expiry = m["end"]*1000
    arrival_due = sent + delay
    cutoff = min(expiry, arrival_due + 3000)
    # Without a new order-book snapshot, a limit or a historic venue trade does not fill a taker order.
    arrival = next((r for r in rows if r[3] == "q" and r[1] >= arrival_due and r[0] < cutoff), None)
    limit = max(BANDS[band][0], bid) if mode == "maker" else ask
    if mode == "maker" and limit >= ask:
        return {"skip": "no_passive_price"}
    obs = [(sent, "signal", limit, 0)]
    if not arrival or (mode == "taker" and arrival[4] > limit) or (mode == "maker" and arrival[4] <= limit):
        obs.append((arrival[0] if arrival else cutoff, "cancel", 0, 0))
        return {"side": side, "events": obs}
    if mode == "taker":
        obs.append((arrival[0], "take", arrival[4], arrival[5]))
    else:
        deadline = min(arrival[0] + 30000, expiry)
        seen = set()
        for rec, src, _, kind, px, size, tx in rows:
            if kind != "s" or src <= arrival[0] or rec >= deadline or px >= limit:
                continue
            token = (tx, src, px, size)
            if token in seen:
                continue
            seen.add(token)
            # Credit only 25% of observed SELL volume strictly through our resting limit.
            obs.append((rec, "maker_fill", limit, size/4))
        obs.append((deadline, "expire", 0, 0))
    return {"side": side, "events": obs}


def run(markets, mode, delay, initial, budgets, rate_override=None):
    slot = {(m["slug"],band):m for m in markets for band in m["touches"]}
    timeline, rows = [], []
    orders, sides = {}, {}
    counts = Counter()
    fallback = max([m["end"]*1000 for m in markets]+[m["resolved_at"] or 0 for m in markets])+1
    priority = {"cancel":0, "expire":0, "take":1, "maker_fill":1, "settle":2, "signal":3}
    for key, market in slot.items():
        intent = market_events(market, key[1], mode, delay)
        if not intent or intent.get("skip"):
            counts[intent["skip"] if intent else "ambiguous"] += 1
            continue
        sides[key] = intent["side"]
        for at, kind, px, depth in intent["events"]:
            timeline.append((at, priority[kind], key, kind, px, depth))
        timeline.append((market["resolved_at"] or fallback, priority["settle"], key, "settle", 0, 0))
    cash = initial * SCALE
    for at, _, key, action, px, depth in sorted(timeline):
        m = slot[key]
        rate = m["rate"] if rate_override is None else rate_override
        fee = (Decimal(str(rate)) if mode=="taker" else Decimal(0), 1)
        if action == "signal":
            counts["signals"] += 1
            budget = budgets[key[1]] * SCALE
            if cash < budget:
                counts["insufficient_cash"] += 1
                continue
            desired = affordable(budget, px*100, fee)
            if desired < units(m["minimum"]) or cost(px*100, desired) < SCALE:
                counts["below_minimum"] += 1
                continue
            cash -= budget
            orders[key] = dict(reserved=budget, qty=0, debit=0, fee=0, desired=desired)
            continue
        order = orders.get(key)
        if order is None:
            continue
        if action in ("take", "maker_fill") and order["reserved"] > 0:
            # Both intended limit-order quantity and displayed/penetrating size bind, including price improvement.
            lots = int((Decimal(str(depth))*SCALE/LOT).to_integral_value(rounding=ROUND_DOWN))
            qty = min(lots*LOT,order["desired"]-order["qty"],affordable(order["reserved"],px*100,fee))
            if action == "take" and (qty < units(m["minimum"]) or cost(px*100,qty) < SCALE):
                counts["arrival_below_minimum"] += 1
                qty = 0
            charge = fee_for(qty,px*100,fee)
            paid = cost(px*100,qty) + charge
            order["reserved"] -= paid
            order["debit"] += paid
            order["fee"] += charge
            order["qty"] += qty
            if action == "take" or order["qty"] == order["desired"]:
                cash += order["reserved"]
                order["reserved"] = 0
        elif action in ("cancel", "expire"):
            cash += order["reserved"]
            order["reserved"] = 0
        elif action == "settle":
            assert order["reserved"] == 0
            won = sides[key] == m["winner"]
            payout = order["qty"] if won else 0
            cash += payout
            if order["qty"]:
                rows.append(dict(slug=m["slug"], minutes=m["minutes"], start=m["start"], band=key[1], won=won,
                                 qty=order["qty"], debit=order["debit"], fee=order["fee"], net=payout-order["debit"],
                                 settled_at=at, delayed_label=m["resolved_at"] is None))
            del orders[key]
        assert cash >= 0
    assert not orders and cash == initial*SCALE + sum(r["net"] for r in rows)
    return {"initial": initial, "budgets": budgets, "mode": mode, "delay_ms": delay, "rate_override": rate_override,
            "ending_cash": round(cash/SCALE,6), "counts":dict(counts), "overall":summarize(rows),
            "per_leg":{band:summarize([r for r in rows if r["band"]==band]) for band in BANDS},
            "per_period":{str(t):summarize([r for r in rows if r["minutes"]==t]) for t in (5,15)},
            "by_group":{f"{t}m/{band}":summarize([r for r in rows if r["minutes"]==t and r["band"]==band])
                        for t in (5,15) for band in BANDS},
            "per_day":{str(day):summarize([r for r in rows if r["start"]//86400==day])
                       for day in sorted({m["start"]//86400 for m in markets})},
            "terminal_only_settlements": sum(r["delayed_label"] for r in rows)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input",type=Path,default=HERE/"opportunities.json.gz")
    parser.add_argument("--output",type=Path,default=HERE/"results.json")
    parser.add_argument("--book-only",action="store_true",help="Omit passive order tests when there is no sell tape")
    args = parser.parse_args()
    with gzip.open(args.input,"rt") as f:
        markets = json.load(f)["markets"]
    if len({m["slug"] for m in markets}) != len(markets):
        raise ValueError("Duplicate market")
    default_budgets = {"tail":50,"regular":650}
    result = {"coverage":{}, "scenarios":[]}
    for period in (5,15):
        current = [m for m in markets if m["minutes"]==period]
        result["coverage"][str(period)] = dict(markets=len(current), with_books=sum(m["books"]>0 for m in current),
              books=sum(m["books"] for m in current), witnessed_resolution=sum(bool(m["resolved_at"]) for m in current),
              signals=dict(Counter(b for m in current for b in m["touches"])))
    for mode, lag, capital, budgets, fee_override in (
        ("taker",1000,10000,default_budgets,None),
        ("taker",3000,10000,default_budgets,None),
        ("maker",1000,10000,default_budgets,None),
        ("taker",1000,1000,{"tail":5,"regular":65},None),
        ("taker",1000,10000,default_budgets,.05),
    ):
        if args.book_only and (mode == "maker" or fee_override is not None):
            continue
        result["scenarios"].append(run(markets,mode,lag,capital,budgets,fee_override))
    result["standalone"] = {}
    for minutes in sorted({m["minutes"] for m in markets}):
        for band in BANDS:
            subset = [{**m,"touches":{band:m["touches"][band]} if band in m["touches"] else {}}
                      for m in markets if m["minutes"]==minutes]
            isolated = run(subset,"taker",1000,10000,default_budgets)
            result["standalone"][f"{minutes}m/{band}"] = isolated["overall"]
    day = max(m["start"] for m in markets)//86400
    result["last_day_fresh"] = run([m for m in markets if m["start"]//86400 == day],
                                   "taker",1000,10000,default_budgets)
    args.output.write_text(json.dumps(result, indent=2)+"\n")


if __name__ == "__main__":
    main()
