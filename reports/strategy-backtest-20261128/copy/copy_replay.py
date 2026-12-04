"""Reconcile public activity, recorded signal-to-fill allocations, and the Paper cash ledger."""
from collections import Counter, defaultdict
from datetime import UTC, datetime
import gzip
import json
from pathlib import Path
from statistics import median
import sys

DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DIR.parents[2] / "src"))
from polybot2other.copy_market import SCALE, WALLET, signals, units as micro_units


def read(name):
    with gzip.open(DIR / name, "rt") as file:
        return json.load(file)


def ms_range(values):
    return {"min_s": min(values)/1000, "median_s": median(values)/1000, "max_s": max(values)/1000} if values else None


def historical_tape(prestart, archive):
    captures = {c["condition"]: c for c in archive["contracts"]}
    considered = covered = observed = compatible = 0
    for r in prestart:
        c = captures.get(r["cond"])
        if c is None:
            continue
        considered += 1
        first, last = r["at"] + 5, r["at"] + 90
        if not c["exhausted"] and (c["min_timestamp"] is None or c["min_timestamp"] >= first):
            continue
        covered += 1
        prices = [micro_units(t["price"]) for t in c["prints"]
                  if first <= t["timestamp"] <= last and t["side"] == r["side"] and t["token_id"] == r["token"]]
        observed += bool(prices)
        tolerance = min(5000, r["price"] // 20)
        if r["side"] == "BUY":
            compatible += any(p <= r["price"] + tolerance for p in prices)
        else:
            compatible += any(p >= r["price"] - tolerance for p in prices)
    return {"selected_conditions": len(captures), "considered_source_fills": considered,
            "fully_covered_windows": covered, "market_taker_rows_read": sum(c["examined_trades"] for c in captures.values()),
            "with_another_same_side_print_s5_to_s90": observed,
            "with_same_side_print_inside_gross_price_tolerance": compatible}


def run():
    db = read("ledger.json.gz")
    public = read("public-activity.json.gz")
    assert public["wallet"] == WALLET and public["end"] == db["meta"]["last_poll"]
    start = db["meta"]["start"]
    official = signals(public["rows"])
    source_new = {r["key"]: r for r in official if r["at"] > start}
    recorded_new = {r["key"]: r for r in db["signals"] if start < r["at"] <= public["end"]}
    pre = [r for r in official if r["at"] <= start]
    filled = [r for r in recorded_new.values() if r["filled"] > 0]
    units = lambda v: round(v / SCALE, 6)
    cash = 100 * SCALE
    positions = defaultdict(lambda: {"shares": 0, "basis": 0})
    realized = 0
    fees = 0
    for fill in db["fills"]:
        holding = positions[fill["token"]]
        fees += fill["fee"]
        if fill["side"] == "BUY":
            cost = fill["gross"] + fill["fee"]
            holding["shares"] += fill["qty"]
            holding["basis"] += cost
            cash -= cost
        else:
            assert 0 < fill["qty"] <= holding["shares"]
            removed = holding["basis"] * fill["qty"] // holding["shares"]
            net = fill["gross"] - fill["fee"]
            assert net - removed == fill["pnl"]
            holding["basis"] -= removed
            holding["shares"] -= fill["qty"]
            realized += net - removed
            cash += net
    assert cash == db["wallet_cash"]
    assert {k: (v["shares"], v["basis"]) for k, v in positions.items() if v["shares"]} == {
        r["token"]: (r["shares"], r["basis"]) for r in db["holdings"]}
    assert sum(r["filled"] for r in filled) == sum(r["qty"] for r in db["fills"] if r["side"] == "BUY")
    mark = None
    if all(r["mark"] is not None for r in db["holdings"]):
        mark = sum(r["shares"]*r["mark"]//SCALE for r in db["holdings"])
    basis = sum(r["basis"] for r in db["holdings"])
    return {"window_utc": [datetime.fromtimestamp(t, UTC).isoformat() for t in (start, public["end"])],
            "prestart_public": {"rows":len(pre), "conditions":len({r["cond"] for r in pre}),
                                "counts":dict(Counter(r["side"] for r in pre)),
                                "retained_as_history":sum(r["state"] == "HISTORY" for r in db["signals"])},
            "prestart_tape_probe": historical_tape(pre, read("prestart-tape.json.gz")),
            "poststart_public":len(source_new), "poststart_recorded":len(recorded_new),
            "matched_by_source_fill_key":len(source_new.keys() & recorded_new.keys()),
            "missing_from_ledger":len(source_new.keys()-recorded_new.keys()),
            "ledger_extras":len(recorded_new.keys()-source_new.keys()), "signals_with_fill_allocation": len(filled),
            "detection_lag":ms_range([r["seen_ms"] - r["at"]*1000 for r in recorded_new.values()]),
            "lag_to_last_allocated_fill":ms_range([r["fill_ms"]-r["at"]*1000 for r in filled]),
            "source_notional_usd":units(sum(r["notional"] for r in recorded_new.values())),
            "wanted_usd_buy":units(sum(r["wanted"] for r in recorded_new.values() if r["side"]=="BUY")),
            "bought_including_fee_usd":units(sum(r["gross"]+r["fee"] for r in db["fills"] if r["side"]=="BUY")),
            "recorded_fill_types":dict(Counter(r["side"] for r in db["fills"])), "fees_usd":units(fees),
            "realized_usd":units(realized), "remaining_cost_usd":units(basis),
            "bid_value_usd":units(mark) if mark is not None else None,
            "marked_unrealized_usd":units(mark-basis) if mark is not None else None,
            "marked_total_usd":units(realized+mark-basis) if mark is not None else None,
            "cash_usd":units(cash), "as_of":db["as_of"],
            "last_bid_time_utc":[datetime.fromtimestamp(r["mark_at"]/1000,UTC).isoformat() for r in db["holdings"] if r["mark_at"]],
            "current_depth_rows":db["current_depth_rows"]}


if __name__ == "__main__":
    print(json.dumps(run(), indent=2))
