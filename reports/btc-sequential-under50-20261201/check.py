"""Check execution and settlement independently; reprice the primary orders in OutcomeTick."""
from collections import Counter, defaultdict
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
import gzip
import json
import sys

from market_data import HERE, SIDES, official_receipts, read_hour
from protocol import BASKET_USD, SCENARIOS, SHARES, hours

sys.path.insert(0, str(HERE.parent / "btc-main-pair-20261130"))
from framework import ConfirmAtBook, Dataset, run

MICRO = Decimal(".000001")
CENTISHARE = Decimal(".01")
FEE_PRECISION = Decimal(".00001")
ONE = 1_000_000


def reprice(book, limit, fraction, rate):
    remaining = Decimal(SHARES)
    limit = Decimal(limit) / ONE
    depth = []
    spent = fee = 0
    for p, q in book[8]:
        if not remaining:
            break
        price = Decimal(str(p))
        available = (Decimal(str(q)) * fraction).quantize(CENTISHARE, rounding=ROUND_FLOOR)
        if not available:
            continue
        if price > limit:
            if not depth:
                depth.append(dict(price=str(price), size=str(available)))
            break
        depth.append(dict(price=str(price), size=str(available)))
        take = min(remaining, available)
        notional = (take * price).quantize(MICRO, rounding=ROUND_CEILING)
        charge = (take * rate * price * (1-price)).quantize(FEE_PRECISION, rounding=ROUND_HALF_UP)
        spent += int((notional + charge) * ONE)
        fee += int(charge * ONE)
        remaining -= take
    return depth, None if remaining else (spent, fee)


def confirm_batch(batch):
    if not batch:
        return 0
    contracts, books, orders, expected = [], [], {}, {}
    for i, (m, side, arrival, limit, book, depth, fill) in enumerate(batch):
        key = str(i)
        ids = [key + "u", key + "d"]
        contracts.append(dict(market_id=key, token_ids=ids, labels=list(SIDES), start_ts_ms=m.start*1000,
                              trading_end_ts_ms=(m.start+300)*1000, fee=dict(model="polymarket-taker-v1", rate=float(m.rate)),
                              resolution=dict(outcome=SIDES[m.winner].upper(), resolved_ts_ms=m.settled_ms)))
        books.append(dict(event_type="book", market=key, asset_id=ids[side], timestamp=str(arrival),
                          bids=[dict(price=str(book[0]), size=str(book[1]))], asks=depth))
        orders[key] = (SIDES[side].upper(), SHARES, limit/ONE)
        if fill is not None:
            expected[key] = ((SHARES if m.winner == side else 0) - fill[0]/ONE, fill[1]/ONE)
    replay = run(ConfirmAtBook, Dataset.from_frames(contracts, books), params=dict(orders=orders),
                 datasets=["book"], workers=1, fok=True)
    maximum = 0.
    for trade in replay.trades:
        assert trade["how"] == "settled"
        pnl, fee = expected.pop(trade["market_id"])
        maximum = max(maximum, abs(pnl-trade["pnl"]), abs(fee-trade["fees"]))
    assert not expected and maximum < .00015, (len(expected), maximum)
    return maximum


def main():
    with gzip.open(HERE/"orders.json.gz", "rt") as f:
        accounts = json.load(f)
    reports = json.loads((HERE/"results.json").read_bytes())["scenarios"]
    grouped = defaultdict(list)
    for policy, rows in accounts.items():
        assert len(rows) == len({r["market"] for r in rows})
        for row in rows:
            grouped[row["market"]].append((policy, row))
    labels = official_receipts()
    totals = Counter()
    account_net = Counter()
    single_sides = defaultdict(Counter)
    batch = []
    max_difference = 0.
    for _, hour in hours():
        for market, frames in read_hour(hour, labels):
            for policy, row in grouped.pop(market.slug, []):
                mode = policy.rsplit("_", 1)[1]
                latency, depth_fraction = SCENARIOS[mode]
                fraction = Decimal(str(depth_fraction))
                assert row["winner"] == SIDES[market.winner] and row["settled_ms"] == market.settled_ms
                last_ack, confirmed, spent, fees, hit_unknown = 0, [], 0, 0, False
                for attempt in row["attempts"]:
                    side, sent, arrival = (attempt[k] for k in ("side", "sent", "arrival"))
                    assert side not in confirmed and not hit_unknown and last_ack <= sent
                    assert arrival == sent + latency*1000 and arrival < (market.start+300)*1000
                    last_ack = arrival + latency*1000
                    signal = frames[sent][side]
                    assert max(signal[5:7]) <= sent and min(signal[5:7]) >= sent-3000
                    limit = attempt["limit"]
                    assert signal[2] <= limit/ONE < .5 and limit % round(float(signal[7])*ONE) == 0
                    _, preview = reprice(signal, limit, fraction, market.rate)
                    assert preview and preview[0]-preview[1] >= ONE
                    current = frames.get(arrival, (None, None))[side]
                    if not current or min(current[5:7]) <= sent or min(current[5:7]) < arrival-3000:
                        assert attempt["status"] == "unknown"
                        hit_unknown = True
                        totals["unknown"] += 1
                        continue
                    assert max(current[5:7]) <= arrival
                    depth, fill = reprice(current, limit, fraction, market.rate)
                    legal_tick = limit % round(float(current[7])*ONE) == 0
                    if not legal_tick:
                        fill = None
                    if fill is None:
                        assert attempt["status"] == "rejected"
                    else:
                        assert attempt["status"] == "filled" and fill == (attempt["spent"], attempt["fee"])
                        confirmed.append(side)
                        spent += fill[0]
                        fees += fill[1]
                    totals["priced_requests"] += 1
                    if policy.startswith("original_") and legal_tick:
                        batch.append((market, side, arrival, limit, current[:8], depth, fill))
                        totals["framework_requests"] += 1
                        totals["framework_fills"] += fill is not None
                        if len(batch) >= 300:
                            max_difference = max(max_difference, confirm_batch(batch))
                            batch.clear()
                assert spent == row["spent"] <= BASKET_USD*ONE and fees == row["fees"]
                assert row["net"] == (market.winner in confirmed)*SHARES*ONE - spent
                assert row["lower_net"] <= row["net"] <= row["upper_net"]
                if len(confirmed) == 2:
                    assert row["net"] + row["fees"] > 0 and confirmed[0] != confirmed[1]
                if len(confirmed) == 1 and policy.startswith("original_"):
                    first = next(a for a in row["attempts"] if a["status"] == "filled")
                    acknowledged = first["arrival"] + latency*1000
                    opposite = 1-first["side"]
                    eligible = [books[opposite] for t, books in frames.items()
                                if t >= acknowledged and t+latency*1000 < (market.start+300)*1000
                                and books[opposite] and min(books[opposite][5:7]) >= t-3000]
                    counts = single_sides[policy]
                    counts["single_confirmed"] += 1
                    counts["first_side_won"] += first["side"] == market.winner
                    if not eligible:
                        counts["no_opposing_observation"] += 1
                    elif any(b[2] < .5 for b in eligible):
                        counts["opposing_ask_seen_under_50"] += 1
                    else:
                        counts["opposing_ask_never_observed_under_50"] += 1
                account_net[policy] += row["net"]
    max_difference = max(max_difference, confirm_batch(batch))
    assert not grouped
    for policy, amount in account_net.items():
        assert amount == round(reports[policy]["full"]["net"] * ONE)
    output = dict(**totals, framework="OutcomeTick", max_usd_difference=max_difference,
                  unpaired_positions=dict(single_sides))
    (HERE/"verification.json").write_text(json.dumps(output, indent=2)+"\n")
    print(output)


if __name__ == "__main__":
    main()
