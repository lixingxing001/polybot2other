"""Replay recorded event prints and official archive outcomes with the strategy's own evaluator."""
from collections import Counter, defaultdict
from datetime import UTC, datetime
import gzip
import json
from pathlib import Path
import sys

DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DIR.parents[2] / "src"))
from polybot2other.independent_event_feed import CATEGORIES, DAY, IndependentEventFeed, points

HOLDOUT = int(datetime(2026, 10, 1, tzinfo=UTC).timestamp())
CATEGORY_ORDER = {name: index for index, (_, name) in enumerate(CATEGORIES)}


def parse():
    with gzip.open(DIR / "event-jobs.json.gz", "rt") as file:
        jobs = json.load(file)
    samples = []
    markets = {}
    for market, best, cutoff in jobs:
        batch = points(market, best, cutoff)
        assert all(market["opened"] <= r["at"] <= r["anchor"] < market["end"]
                   and r["anchor"] < r["closed"] <= r["verified_at"] for r in batch)
        samples.extend(batch)
        markets[market["condition"], market["category"]] = market
    # Duplicate taxonomy labels on one print may enter the matching training cohort.
    # Use a single observation in scoring, with taxonomy priority fixed beforehand.
    ordered = sorted(samples, key=lambda r: (r["anchor"], CATEGORY_ORDER[r["category"]],
                                             r["event"], r["condition"], r["token"]))
    decisions = {}
    for r in ordered:
        decisions.setdefault((r["anchor"], r["condition"], r["token"]), r)
    return samples, list(decisions.values()), markets


def strict(samples, decisions, markets, release_lag):
    # Recorded verification is the first time the collector retrieved a resolved result.
    # Closing time plus a lag is a distinct historical availability assumption.
    labelled = [dict(s, verified_at=s["closed"] + release_lag) if release_lag is not None else s
                for s in samples]
    cohorts = defaultdict(list)
    for s in labelled:
        cohorts[s["category"], s["side"], s["price_band"], s["horizon_band"]].append(s)
    reasons = Counter()
    max_matches = 0
    passed = []
    for r in decisions:
        if r["anchor"] < HOLDOUT:
            continue
        m = markets[r["condition"], r["category"]]
        peers = cohorts[r["category"], r["side"], r["price_band"], r["horizon_band"]]
        decision = IndependentEventFeed.evaluate(m, r["token"], r["price"], r["anchor"], peers)
        max_matches = max(max_matches, decision["n"])
        if decision["allowed"]:
            passed.append(r)
            reasons["passed"] += 1
        elif decision["n"] < 20 or decision["weeks"] < 3:
            reasons["insufficient_events_or_weeks"] += 1
        else:
            reasons["lower_bound_below_price_plus_edge"] += 1
    return {"counts": dict(reasons), "max_prior_matches": max_matches, "passed_events": len({r["event"] for r in passed})}


def select_baseline(decisions):
    choices = {}
    for r in decisions:
        if r["anchor"] >= HOLDOUT and .80 <= r["price"] < .97:
            choices.setdefault(r["event"], r)
    return list(choices.values())


def baseline_cash(rows, friction):
    """Assume five shares per accepted event at the print plus the specified friction."""
    cash, realized_peak, drawdown = 100., 100., 0.
    opened, settled = [], []
    def settle(t):
        nonlocal cash, realized_peak, drawdown
        for entry in sorted(opened[:], key=lambda x: (x["closed"], x["event"])):
            if entry["closed"] > t:
                break
            opened.remove(entry)
            cash += float(entry["win"]) * 5
            settled.append(entry)
            realized = cash + sum(p["basis"] for p in opened)
            realized_peak = max(realized_peak, realized)
            drawdown = max(drawdown, realized_peak - realized)
    capacity_misses = 0
    for r in rows:
        settle(r["anchor"])
        basis = 5 * (r["price"] + friction)
        outstanding = sum(p["basis"] for p in opened)
        category = sum(p["basis"] for p in opened if p["category"] == r["category"])
        if basis > min(cash - 20, 20 - category, 80 - outstanding, 10) + 1e-9:
            capacity_misses += 1
            continue
        opened.append(dict(r, basis=basis))
        cash -= basis
    settle(float("inf"))
    return {"hypothetical_accepted": len(settled), "capacity_misses": capacity_misses,
            "wins": sum(r["win"] for r in settled), "pnl_assuming_fills_usd": round(cash - 100, 2),
            "realized_drawdown_usd": round(drawdown, 2),
            "assumed_cost_per_share_above_print_usd": friction}


def run():
    samples, rows, markets = parse()
    def date(t): return datetime.fromtimestamp(t, UTC).isoformat()
    baseline = select_baseline(rows)
    observed = json.loads((DIR / "observed-paper.json").read_text())
    bought = [r for r in observed["event_orders"] if r["qty"] > 0]
    return {"anchors": len(samples), "deduped_token_anchors": len(rows),
            "unique_parent_events": len({r["event"] for r in rows}),
            "first_utc": date(rows[0]["anchor"]), "last_utc": date(rows[-1]["anchor"]),
            "test_starts_utc": date(HOLDOUT),
            "test_observations": sum(r["anchor"] >= HOLDOUT for r in rows),
            "strict": {name: strict(samples, rows, markets, lag)
                       for name, lag in (("observed_verification", None), ("close_plus_1_day", DAY),
                                         ("close_plus_7_days", 7 * DAY))},
            "baseline_price_signals": {"parents": len(baseline), "wins": sum(r["win"] for r in baseline),
                                       "mean_print": sum(r["price"] for r in baseline) / len(baseline),
                                       "scenario_5_shares": [baseline_cash(baseline, c) for c in (0, .01)]},
            "recorded_paper": {"read_utc": observed["read_utc"], "strict_positions": observed["strict_count"],
                               "baseline": dict(Counter(r["state"] for r in observed["event_orders"])),
                               "baseline_fee_usd": sum(r["fee"] for r in bought) / 1e6,
                               "baseline_filled_cost_usd": sum(r["gross"] + r["fee"] for r in bought) / 1e6}}


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, indent=2))
