"""Reprice an immediate exit for each confirmed single-leg fill of the frozen 99-cent rule.

Send one sell FOK for all held shares after receiving both entry replies. Allow one
outbound latency for those replies, then the same latency for the sell to arrive.
Use the first current book permitting a sale and the minimum legal tick as the limit.
On a confirmed rejection, hold through the official settlement. Never impute a fill
on a missing arrival book. This is a counterfactual on previously reviewed entries.
"""
from collections import Counter, defaultdict
from decimal import Decimal
import gzip
import heapq
import json

from prepare import HERE, POLICY
from replay import CAP, SCALE, SIDES, STARTING, current_book, read_pairs, timestamp
from polybot2other.copy_ledger import LOT
from polybot2other.event_execution import mark_value
from polybot2other.tail_market import units
from polybot2other.twap_ledger import sweep


def exit_single(order, index, data, scenario):
    leg = order["legs"][index]
    row = data["contracts"][index]
    delay = scenario["latency_seconds"] * 1000
    acknowledged = order["arrival"] + delay
    end = order["end"] * 1000
    side = SIDES.index(leg["side"])
    quantity = order["shares"] * SCALE
    frames = {t: (a, b) for t, a, b in data["frames"]}
    for sent in range(acknowledged, end - delay, 1000):
        quote = current_book(frames.get(sent), index, leg["side"], sent)
        if not quote or quantity < units(quote[4]):
            continue
        limit = units(quote[7])
        arrival = sent + delay
        book = current_book(frames.get(arrival), index, leg["side"], arrival)
        attempt = dict(sent=sent, arrival=arrival, limit=limit)
        if (not book or len(book) < 10 or min(book[5], book[6]) <= sent
                or limit % units(book[7])):
            return dict(status="unknown", **attempt)
        assert row["tokens"][side] == leg["token"] and book[9][0] == book[:2]
        fraction = Decimal(str(scenario["depth_fraction"]))
        bids = [(units(p), int(units(q)*fraction/LOT)*LOT) for p, q in book[9] if units(p) >= limit]
        assert all(bids[i][0] > bids[i + 1][0] for i in range(len(bids) - 1))
        venue = dict(bids=bids, fee=(Decimal(str(row["rate"])), 1), minimum=units(book[4]))
        selling = sweep(venue, leg["side"], 0, False, 0, quantity, limit, require_edge=False)
        all_shares = mark_value(venue, quantity)
        if not selling or selling.qty != quantity:
            assert all_shares is None
            return dict(status="unfilled", **attempt)
        assert selling.net == all_shares
        return dict(status="sold", proceeds=selling.net, fee=selling.fee, **attempt)
    return dict(status="no_order")


def compare(orders, exits, scenario):
    pnl_by_time = defaultdict(int)
    counts = Counter()
    cash, releases = STARTING, []
    for order in orders:
        while releases and releases[0][0] <= order["sent"]:
            cash += heapq.heappop(releases)[1]
        # Keep even the once-sold leg's funds reserved until original settlement.
        assert cash >= CAP
        reserve = sum(leg["reserve"] for leg in order["legs"])
        cash -= reserve
        net_lower = 0
        for index, leg in enumerate(order["legs"]):
            assert leg["status"] != "unknown"
            if leg["status"] != "filled":
                continue
            exit_order = exits.get((scenario, order["end"], index))
            counts["held_to_resolution_net"] += leg["net"]
            when = leg["settled"]*1000
            lower = upper = leg["net"]
            if exit_order:
                counts[exit_order["status"]] += 1
                if exit_order["status"] == "sold":
                    when = exit_order["arrival"]
                    lower = upper = exit_order["proceeds"] - leg["spent"]
                    counts["sell_fees"] += exit_order["fee"]
                elif exit_order["status"] == "unknown":
                    # A missing book permits either a sale or a hold. Zero and
                    # one dollar per share bound the value returned in either case.
                    lower = -leg["spent"]
                    upper = order["shares"]*SCALE - leg["spent"]
            net_lower += lower
            counts["net_upper"] += upper
            pnl_by_time[when] += lower
        released_at = max(leg["settled"] for leg in order["legs"])*1000
        heapq.heappush(releases, (released_at, reserve + net_lower))
    cumulative = peak = max_draw = 0
    for _, change in sorted(pnl_by_time.items()):
        cumulative += change
        peak = max(peak, cumulative)
        max_draw = max(max_draw, peak - cumulative)
    assert cash + sum(r for _, r in releases) == STARTING + cumulative
    return dict(held_net=counts["held_to_resolution_net"]/SCALE, exit_net_lower=cumulative/SCALE,
                exit_net_upper=counts["net_upper"]/SCALE, sold=counts["sold"], rejected=counts["unfilled"],
                no_order=counts["no_order"], unknown=counts["unknown"], sell_fees=counts["sell_fees"]/SCALE,
                max_realized_drawdown=max_draw/SCALE if not counts["unknown"] else None)


def main():
    with gzip.open(HERE/"full-orders.json.gz", "rt") as f:
        original = json.load(f)
    strict = {k: original["strict_" + k] for k in ("base", "stress")}
    by_hour = defaultdict(lambda: defaultdict(list))
    for scenario, orders in strict.items():
        for order in orders:
            indices = [i for i, leg in enumerate(order["legs"]) if leg["status"] == "filled"]
            if len(indices) == 1:
                assert order["legs"][1 - indices[0]]["status"] == "unfilled"
                end = order["end"]
                by_hour[(end - 1)//3600*3600][end].append((scenario, order, indices[0]))
    exits = {}
    for hour, relevant in sorted(by_hour.items()):
        for p in read_pairs(hour):
            end = p["contracts"][0]["end"]
            for scenario, order, index in relevant.pop(end, []):
                exits[(scenario, end, index)] = exit_single(order, index, p, POLICY[scenario])
        assert not relevant
    windows = dict(full=(0, 10**11), october=(0, timestamp(POLICY["calendar_utc"]["calibration"][0])))
    for name in ("test", "additional"):
        windows[name] = tuple(map(timestamp, POLICY["calendar_utc"][name]))
    comparisons = {name: {k: compare([o for o in v if start < o["end"] <= stop], exits, k)
                          for k, v in strict.items()} for name, (start, stop) in windows.items()}
    for k, v in strict.items():
        reported = json.loads((HERE/"full.json").read_text())["accounts"]["strict_" + k]
        assert abs(comparisons["full"][k]["held_net"] - reported["net"]) < 1e-6
    (HERE/"unwind.json").write_text(json.dumps(comparisons, indent=2) + "\n")
    with gzip.open(HERE/"unwind-orders.json.gz", "wt") as f:
        json.dump([dict(scenario=k[0], end=k[1], contract_index=k[2], **v)
                   for k, v in sorted(exits.items())], f)
    print(json.dumps(comparisons["full"], indent=2))


if __name__ == "__main__":
    main()
