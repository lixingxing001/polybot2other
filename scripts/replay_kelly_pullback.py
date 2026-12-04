"""Replay saved Kelly forecasts against timestamped top-of-book observations (Paper only)."""
import argparse
from collections import Counter, defaultdict
import gzip
import json
from pathlib import Path
from types import SimpleNamespace

from polybot2other.kelly_entry import plan_watch, review_watch
from polybot2other.kelly_execution import size_order
from polybot2other.main_r1_paper import common_inputs_ready
from polybot2other.models import MarketRound
from polybot2other.paper_execution import ExecutionPolicy, sweep_book
from polybot2other.shared_market_inputs import MarketInputs


def frame_at(row, tick):
    rid, at, reference, price, quotes, error = tick
    market = MarketRound(rid, "BTC", row["end"]-300, row["end"], row["target"],
                         up_token=row["tokens"][0], down_token=row["tokens"][1])
    for book in quotes.values():
        for side in ("bid", "ask"):
            px, size = book.get("best_"+side), book.get(side+"_size")
            book[side+"s"] = [{"price": px, "size": size}] if px and size else []
    return MarketInputs(market, reference, price, quotes, at, str(at), error)


def match(frames, at, side, sizing, info, policy, *, strict_source):
    terms = sizing["terms"]
    arrival = at+policy.arrival_floor_seconds
    for frame in frames:
        t = frame.observed_at
        if t < arrival:
            continue
        if t > arrival+policy.max_poll_lateness_seconds:
            break
        book = frame.quotes.get(side, {})
        if frame.quote_error(side, t):
            continue
        if frame.error or str(book.get("tick_size")) != info["tick_size"]:
            return "unverified", None
        if book["received_ms"] < arrival*1000 or (strict_source and book["source_ms"] < arrival*1000):
            continue
        fill = sweep_book(book, "BUY", terms["limit"], info, notional_budget=terms["notional_budget"],
                          fraction=policy.depth_fraction)
        return ("filled", fill) if fill["shares"] > 0 else ("unfilled", None)
    return "unverified", None


def replay(rows, tape, settings, *, strict_source=False):
    rules = ExecutionPolicy()
    grouped = defaultdict(list)
    candidates = {row["rid"]: row for row in rows if row["p"]["ready"]}
    for tick in tape:
        if tick[0] in candidates:
            grouped[tick[0]].append(frame_at(candidates[tick[0]], tick))
    arms = {"fixed": None, "kelly_010": .1, "kelly_025": .25}
    account = {name: {"submitted": 0, "filled": 0, "unverified": 0, "unfilled": 0, "blocked_by_unknown": 0,
                      "settled": 0, "wins": 0, "pnl": 0., "fees": 0.} for name in arms}
    pending_settlements = {name: [] for name in arms}
    counts, details = Counter(), []
    for row in sorted(candidates.values(), key=lambda r:r["at"]):
        frames = sorted(grouped[row["rid"]], key=lambda f:f.observed_at)
        p, side, at = row["p"], row["side"], row["at"]
        # Decision-time book is the strategy's recorded original ask. Later
        # journal frames are never substituted for that initial observation.
        if not frames:
            counts["missing_archive"] += 1
            continue
        initial = MarketInputs(frames[0].market, {}, {}, {side: {"best_ask": row["signal"]["entry_price"]}},
                               at, str(at), None)
        # The archived original ceiling and first-fill amounts were tick rounded.
        # Obtain tick only from a contemporaneous/pre-signal book of the same token.
        if row["skip"] == "共同机会已离开入场时间窗口":
            counts["outside_window"] += 1
            continue
        ticks = [f.quotes.get(side, {}).get("tick_size") for f in frames if at-5 <= f.observed_at <= at]
        tick_size = next((t for t in reversed(ticks) if t), None)
        if not tick_size:
            counts["missing_original_tick"] += 1
            continue
        info = {**row["info"], "tick_size": str(tick_size)}
        opportunity = {"opportunity_id": row["rid"], "round_id": row["rid"], "side": side,
                       "signal": row["signal"], "raw_score": row["signal"]["confidence"],
                       "decision_at": at, "snapshot_id": str(at), "ceiling": row["ceil"],
                       "quote_cost": row["price"], "paper_limit": row["cap"], "probability": p}
        watch = plan_watch(opportunity, initial, info, settings, at)
        if not watch:
            counts["no_watch"] += 1
            continue
        counts["watched"] += 1
        terminal = "EXPIRED"
        for frame in frames:
            t = frame.observed_at
            if t <= at or not common_inputs_ready(frame, t):
                continue
            book = frame.quotes[side]
            info = {**row["info"], "tick_size": str(book["tick_size"])}
            state, _, trigger = review_watch(watch, frame, info, settings, t)
            if state == "WAITING":
                continue
            terminal = state
            if trigger:
                orders = {}
                for name, fraction in arms.items():
                    stats = account[name]
                    if stats["unverified"]:
                        stats["blocked_by_unknown"] += 1
                        orders[name] = "前笔缺少到达证据，冻结新风险"
                        continue
                    nav = 1000. + sum(pnl for known, pnl in pending_settlements[name] if known <= t)
                    sizing = size_order(book, info, trigger["ceiling"], p["p_conservative"],
                                        nav, min(row["cap"], trigger["visible_budget"]), fraction, paper_limit=row["cap"])
                    if not sizing["allowed"]:
                        orders[name] = sizing["reason"]
                        continue
                    stats["submitted"] += 1
                    result, fill = match(frames, t, side, sizing, info, rules, strict_source=strict_source)
                    stats[result] += 1
                    orders[name] = {"state": result}
                    if fill:
                        stats["fees"] += fill["fee"]
                        orders[name].update(cash=fill["cash"], shares=fill["shares"])
                        if row["out"] is not None:
                            pnl = (fill["shares"] if row["out"] == side else 0.)-fill["cash"]
                            stats["settled"] += 1
                            stats["wins"] += int(pnl > 0)
                            stats["pnl"] += pnl
                            pending_settlements[name].append((row["label"], pnl))
                            orders[name]["pnl"] = pnl
                details.append({"round_id": row["rid"], "decision_at": t, "wait_seconds": round(t-at, 2),
                                "offer": book["best_ask"], "limit": trigger["ceiling"], "accounts": orders})
            break
        counts[terminal] += 1
    return {"qualified": len(candidates), "archive_frames": sum(map(len, grouped.values())),
            "outcomes": dict(counts), "accounts": account, "triggers": details}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("observations", type=Path)
    cli.add_argument("books", type=Path)
    cli.add_argument("--strict-source", action="store_true")
    args = cli.parse_args()
    root = Path(__file__).resolve().parents[1]
    config = json.loads((root/"deploy/kelly-paper/kelly.example.json").read_text())
    with gzip.open(args.books, "rt") as stream:
        report = replay(json.loads(args.observations.read_text()), map(json.loads, stream),
                        SimpleNamespace(**config["base_main"]), strict_source=args.strict_source)
    print(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False))
