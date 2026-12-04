"""Independent OutcomeTick settlement and fee audit for consensus fills in frozen inputs."""

from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import datetime, timezone
from importlib.metadata import version
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[3] / "src"))

from confirmed import chain_labels, recover
from study import basis

HERE = Path(__file__).resolve().parent
SPEC = spec_from_file_location(
    "direction_sdk_audit", HERE.parent / "direction/verify_framework.py"
)
DIRECTION = module_from_spec(SPEC)
SPEC.loader.exec_module(DIRECTION)
MICRO = 1_000_000
ROUNDING_EPS = 0.0000100001


def scenarios():
    confirmed = json.loads((HERE / "confirmed.json").read_text())
    groups = {f"confirmed/{name}": pair for name, pair in confirmed.items()}
    for name in ("dev", "test", "october"):
        groups[f"confirmation/{name}"] = json.loads(
            (HERE / f"confirmation-{name}.json").read_text()
        )["scenarios"]
    return {
        (name, scenario): report
        for name, pair in groups.items()
        for scenario, report in zip(("base", "stress"), pair, strict=True)
    }


def original_fills(groups):
    wanted = defaultdict(set)
    for group in groups.values():
        for trade in group["records"]:
            wanted[trade["market"]].add(trade["arrival_us"])
    days = sorted(
        {
            datetime.fromtimestamp(int(slug.rsplit("-", 1)[1]), timezone.utc)
            .date()
            .isoformat()
            for slug in wanted
        }
    )
    labels = chain_labels()
    quotes = {}
    for day in days:
        if day == "2026-10-18":
            source = basis.lead.october()
        else:
            source = recover(basis.lead.pm.day_data(day), labels)
        for slug, start, books, _, metadata, release, winner in source:
            if slug not in wanted:
                continue
            fee = metadata["fee_schedule"]
            assert fee["exponent"] == 1 and fee["rate"] >= 0
            times = [b[0] for b in books]
            for arrival in wanted[slug]:
                i = bisect_left(times, arrival)
                candidates = []
                while i < len(books) and books[i][0] == arrival:
                    candidates.append(books[i])
                    i += 1
                assert candidates, (slug, arrival)
                quotes[(slug, arrival)] = (
                    candidates,
                    start,
                    release,
                    winner,
                    fee["rate"],
                    metadata["minimum"],
                )
    assert len(quotes) == sum(map(len, wanted.values()))
    return quotes


def audit(group, scenario, quotes):
    markets, frames, orders = [], [], {}
    rates = Counter()
    expected = {}
    for trade in group["records"]:
        slug, arrival = trade["market"], trade["arrival_us"]
        assert slug not in expected
        candidates, start, release, winner, rate, minimum = quotes[(slug, arrival)]
        due = trade["signal_us"] + (1_500_000 if scenario == "stress" else 500_000)
        # Multiple updates can share one receipt timestamp. Use the first exchange-fresh one.
        quote = next(
            b for b in candidates if due < b[1] <= arrival and arrival - b[1] <= MICRO
        )
        _, _, bid, ask, size = quote
        px = round(ask + (0.01 if scenario == "stress" else 0.0), 6)
        assert (
            0 < bid < ask <= px
            and px == trade["price"]
            and minimum <= trade["qty"] <= size
        )
        assert (
            due <= arrival <= due + 2 * MICRO
            and arrival < start + 300 * MICRO <= release
        )
        assert (
            release == trade["settled_us"]
            and winner == trade["winner"]
            and winner in ("yes", "no")
        )
        gross = px * trade["qty"]
        assert abs(gross + trade["fee"] - trade["paid"]) < 1e-9
        assert abs(round(gross * rate * (1 - px), 5) - trade["fee"]) < 1e-9
        rates[str(rate)] += 1
        # PMData normalizes Up top-of-book. The two token IDs below are SDK routing aliases.
        up, down = slug + "-UP", slug + "-DOWN"
        result = "UP" if winner == "yes" else "DOWN"
        markets.append(
            dict(
                market_id=slug,
                token_ids=[up, down],
                labels=["Up", "Down"],
                start_ts_ms=start // 1000,
                trading_end_ts_ms=(start + 300 * MICRO) // 1000,
                fee={"model": "polymarket-taker-v1", "rate": rate},
                resolution={"outcome": result, "resolved_ts_ms": release // 1000},
            )
        )
        # Up ask depth is from the archive. Bid depth is unused by a buy; omit the bid ladder.
        frames.append(
            dict(
                event_type="book",
                market=slug,
                asset_id=up,
                timestamp=str(arrival // 1000),
                bids=[],
                asks=[dict(price=str(px), size=str(size))],
            )
        )
        orders[slug] = ("UP", trade["qty"], px)
        expected[slug] = trade
    assert len(markets) == group["settled"] and group["open"] == 0
    result = DIRECTION.run(
        DIRECTION.Audit,
        DIRECTION.Dataset.from_frames(markets, frames),
        params={"orders": orders},
        datasets=["book"],
        workers=1,
        fok=True,
    )
    actual = {r["market_id"]: r for r in result.trades}
    assert (
        len(actual) == len(result.trades) == len(expected)
        and actual.keys() == expected.keys()
    )
    assert abs(sum(r["pnl"] for r in expected.values()) - group["net"]) < 1e-6
    assert abs(sum(r["fee"] for r in expected.values()) - group["fees"]) < 1e-6
    fee_error = pnl_error = paid_error = 0
    for slug, t in expected.items():
        a = actual[slug]
        assert a["how"] == "settled" and a["side"] == "UP"
        assert a["size"] == t["qty"] and abs(a["entry_px"] - t["price"]) < 1e-12
        assert (
            a["opened_ms"] == t["arrival_us"] // 1000
            and a["closed_ms"] == t["settled_us"] // 1000
        )
        assert a["exit_px"] == float(t["winner"] == "yes") and a["outcome"] == (
            "UP" if t["winner"] == "yes" else "DOWN"
        )
        fee_error = max(fee_error, abs(a["fees"] - t["fee"]))
        pnl_error = max(pnl_error, abs(a["pnl"] - t["pnl"]))
        paid_error = max(
            paid_error, abs(a["entry_px"] * a["size"] + a["fees"] - t["paid"])
        )
    assert max(fee_error, pnl_error, paid_error) < ROUNDING_EPS
    net = sum(a["pnl"] for a in actual.values())
    return {
        "fills": len(actual),
        "historical_rates_by_fills": dict(rates),
        "ledger_net": group["net"],
        "sdk_net": round(net, 8),
        "sdk_minus_ledger_net": round(net - group["net"], 8),
        "ledger_fees": group["fees"],
        "sdk_fees": round(sum(a["fees"] for a in actual.values()), 8),
        "payout": sum(a["exit_px"] * a["size"] for a in actual.values()),
        "max_abs_per_fill": {
            "entry_price": 0,
            "shares": 0,
            "payout": 0,
            "fee": round(fee_error, 8),
            "spend": round(paid_error, 8),
            "net": round(pnl_error, 8),
        },
    }


def main():
    groups = scenarios()
    quotes = original_fills(groups)
    result = {
        "sdk": "OutcomeTick",
        "version": version("outcometick"),
        "scope": "External strategy and ledger determine qualified signals and selected FOK fills. OutcomeTick independently executes those buys on archived arrival ask depth with a one-cent stress adjustment when specified, charges each market's archived fee rate and settles its official result. Rejected signals and shared cash allocation are outside SDK matching.",
        "rounding": "Ledger rounds each fee to 5 decimal places. Per-fill fee, spend and net differences up to $0.00001 are accepted.",
        "quantity": "Each summary reports scenario fills; trades of different strategies or scenarios may refer to the same market.",
        "scenarios": {
            f"{group}/{scenario}": audit(data, scenario, quotes)
            for (group, scenario), data in groups.items()
        },
    }
    (HERE / "framework-check.json").write_text(json.dumps(result, indent=2) + "\n")
    for name, r in result["scenarios"].items():
        print(
            name,
            r["fills"],
            r["ledger_net"],
            r["sdk_net"],
            r["max_abs_per_fill"]["net"],
        )


if __name__ == "__main__":
    main()
