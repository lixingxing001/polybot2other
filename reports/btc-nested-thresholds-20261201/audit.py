"""Independently reprice FOK requests at arrival and verify each dated official payout."""
import gzip
import json
import math
import sys
from collections import Counter, defaultdict
from decimal import Decimal, ROUND_FLOOR

from prepare import HERE, POLICY, paths
from replay import hours_for, read_pairs, SIDES
sys.path.insert(0, str(HERE.parent / "btc-main-pair-20261130"))
from framework import ConfirmAtBook, Dataset, run


def checked(section):
    with gzip.open(HERE/f"{section}-orders.json.gz","rt") as f:
        orders = json.load(f)
    summary = json.loads((HERE/f"{section}.json").read_bytes())
    by_end = defaultdict(list)
    for account, pairs in orders.items():
        assert len({p["end"] for p in pairs}) == len(pairs)
        for pair in pairs:
            by_end[pair["end"]].append((account,pair))
    markets, books, intents, expected = [], [], {}, {}
    totals = defaultdict(Counter)
    for hour in hours_for(section):
        if not (paths(hour)[1]/"pairs.json.gz").exists():
            continue
        for data in read_pairs(hour):
            long, short = data["contracts"]
            assert long["end"] == short["end"] and short["start"]-long["start"] == 600
            if long["end"] not in by_end:
                continue
            frames = {t:(a,b) for t,a,b in data["frames"]}
            for account, pair in by_end.pop(long["end"]):
                scenario = POLICY[account.split("_")[1]]
                sent, arrival, qty = pair["sent"], pair["arrival"], pair["shares"]
                assert arrival-sent == 1000*scenario["latency_seconds"] and arrival < long["end"]*1000
                assert sum(leg["reserve"] for leg in pair["legs"]) <= 20_000_000
                rates = [r["rate"] for r in (long,short)]
                prices = [frames[sent][i][SIDES.index(leg["side"])][2] for i,leg in enumerate(pair["legs"])]
                costs = [p+r*p*(1-p) for p,r in zip(prices,rates)]
                for i, leg in enumerate(pair["legs"]):
                    r = (long,short)[i]
                    side = SIDES.index(leg["side"])
                    quote = frames[sent][i][side]
                    assert r["condition"] == leg["market"] and r["tokens"][side] == leg["token"]
                    assert max(data["openings"][i][0],data["openings"][i][2]) <= sent
                    assert max(quote[5:7]) <= sent
                    if account.startswith("flex_"):
                        limit, tick = leg["limit"]/1e6, float(quote[7])
                        def cost_at(price):
                            return price + rates[i]*price*(1-price)
                        cap = costs[i] + (.99-sum(costs))/2
                        assert quote[2] <= limit+1e-9 and cost_at(limit) <= cap+1e-9
                        assert limit+tick >= 1-1e-9 or cost_at(limit+tick) > cap-1e-9
                    else:
                        assert round(quote[2]*1e6) == leg["limit"]
                    assert qty <= quote[3]*scenario["depth_fraction"] and qty >= r["minimum"]
                    assert qty*leg["limit"] >= 1_000_000
                    assert r["winner"] == (0 if r["final"] >= r["opening"] else 1)
                    assert leg["won"] == (side == r["winner"])
                    totals[account]["net"] += leg["net"]
                    totals[account]["lower"] += leg["lower"]
                    totals[account]["unknown"] += leg["status"] == "unknown"
                    if leg["status"] == "unknown":
                        assert leg["lower"] == (0 if leg["won"] else -leg["reserve"])
                        continue
                    b = frames[arrival][i][side]
                    assert min(b[5:7]) > sent and max(b[5:7]) <= arrival
                    assert b[5] > quote[5] and leg["settled"] >= r["closed"]
                    key = str(len(markets))
                    tokens = [key+"u",key+"d"]
                    markets.append(dict(market_id=key,token_ids=tokens,labels=list(SIDES),start_ts_ms=r["start"]*1000,
                        trading_end_ts_ms=r["end"]*1000,fee={"model":"polymarket-taker-v1","rate":r["rate"]},
                        resolution=dict(outcome=SIDES[r["winner"]].upper(),resolved_ts_ms=leg["settled"]*1000)))
                    asks = []
                    for price, shown in b[8]:
                        available = (Decimal(str(shown))*Decimal(str(scenario["depth_fraction"]))).quantize(
                            Decimal(".01"),rounding=ROUND_FLOOR)
                        if available:
                            asks.append({"price":str(price),"size":str(available)})
                    books.append(dict(event_type="book",market=key,asset_id=tokens[side],timestamp=str(arrival),
                        bids=[{"price":str(b[0]),"size":str(b[1])}],asks=asks))
                    intents[key] = (leg["side"].upper(),qty,leg["limit"]/1e6)
                    if leg["status"] == "filled":
                        expected[key] = (leg["net"]/1e6,leg["fee"]/1e6)
                        assert leg["net"] == qty*1_000_000*leg["won"]-leg["spent"]
                    else:
                        assert leg["spent"] == leg["net"] == 0
    assert not by_end
    for k, v in summary["accounts"].items():
        assert math.isclose(v["net"],totals[k]["net"]/1e6,abs_tol=1e-7)
        assert math.isclose(v["lower_net"],totals[k]["lower"]/1e6,abs_tol=1e-7)
        assert v["unknown_legs"] == totals[k]["unknown"]
    seen = set()
    error = 0.
    if markets:
        replay = run(ConfirmAtBook,Dataset.from_frames(markets,books),params={"orders":intents},
                     datasets=["book"],workers=1,fok=True)
        for trade in replay.trades:
            key = trade["market_id"]
            assert key not in seen and trade["how"] == "settled"
            seen.add(key)
            net,fees = expected[key]
            error = max(error,abs(trade["pnl"]-net),abs(trade["fees"]-fees))
    assert seen == set(expected) and error < .00015,(len(seen),len(expected),error)
    return dict(engine="OutcomeTick",replayed_priced_legs=len(markets),matched_fills=len(seen),
                confirmed_unfilled=len(markets)-len(seen),unknown_legs=sum(v["unknown"] for v in totals.values()),
                largest_usd_difference=error)


if __name__ == "__main__":
    sections = sys.argv[1:] or ["test","additional"]
    for name in sections:
        verification = checked(name)
        (HERE/f"{name}-audit.json").write_text(json.dumps(verification,indent=2)+"\n")
        print(name,verification)
