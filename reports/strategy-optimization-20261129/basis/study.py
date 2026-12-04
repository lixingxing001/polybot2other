"""Project the final minute fixing from visible spot data at two different venues."""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from statistics import median
import argparse, csv, gzip, json, math, sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE.parent / "direction"))
import fixing

spec = spec_from_file_location("lead", HERE.parent / "spot-lead/study.py")
lead = module_from_spec(spec)
spec.loader.exec_module(lead)
S = 1_000_000


def feed(day):
    if day.startswith("2026-08"):
        return (
            fixing.load_oracle(day, "chainlink_streams"),
            fixing.load_oracle(day, "chainlink_streams_twap60s"),
        )
    archive = ROOT / "data/backtest-cache/outcometick/polymarket-data-samples"

    def get(pattern):
        d = {}
        with gzip.open(next(archive.rglob(pattern)), "rt") as f:
            for r in csv.DictReader(f):
                s = int(r["feed_ts_ms"]) // 1000
                d.setdefault(s, (int(r["recv_ms"]) * 1000, float(r["value"])))
        return d

    return get("BTCUSD-prices-*.csv.gz"), get("*twap60s-prices*.csv.gz")


def estimate(sec, target, end, spot, bars):
    last = sec - 1
    if last not in bars:
        return
    at = sec * S
    # Compare oracle at epoch j with Binance close just before epoch j.
    basis = [
        spot[s][1] - bars[s]
        for s in range(last - 90, last)
        if s in bars and s in spot and spot[s][0] <= at
    ]
    if len(basis) < 72:
        return
    current = bars[last] + median(basis)
    left = end - sec
    observed = [
        spot[s][1] for s in range(end - 59, sec + 1) if s in spot and spot[s][0] <= at
    ]
    fixed = max(0, 60 - left)
    if len(observed) < max(0, 0.85 * fixed - 1):
        return
    projected = (sum(observed) + current * (60 - len(observed))) / 60
    prices = [bars[s] for s in range(last - 180, last + 1) if s in bars]
    if len(prices) != 181:
        return
    sigma = max(
        0.0005 / math.sqrt(60),
        math.sqrt(sum(math.log(b / a) ** 2 for a, b in zip(prices, prices[1:])) / 180),
    )
    risk = math.sqrt(left - 40) if left >= 60 else left * math.sqrt(left / 3) / 60
    risk = math.sqrt(risk * risk + 1)
    denom = current * sigma * risk
    z = (projected - target - current * 0.0002) / denom
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def signal(m, spot, twap, bars):
    _, start_us, book, _, cfg, *_ = m
    start = start_us // S
    end = start + 300
    if not book or start not in twap or "fee_schedule" not in cfg:
        return {}
    fee = cfg["fee_schedule"]
    if fee.get("exponent") != 1:
        return {}
    times = [r[0] for r in book]
    out = {}
    for sec in range(end - 180, end - 14, 2):
        at = sec * S
        i = bisect_right(times, at) - 1
        if i < 0:
            continue
        rx, src, bid, ask, size = book[i]
        if not (
            0.10 <= ask <= 0.90
            and 0 < bid < ask
            and ask - bid <= 0.03000001
            and at - S <= min(rx, src) <= max(rx, src) <= at
        ):
            continue
        if twap[start][0] > at:
            continue
        limit = round(ask + 0.01, 6)
        qty = max(5, cfg["minimum"], math.ceil(100 / ask) / 100)
        if qty > size or qty * limit * (1 + fee["rate"] * (1 - limit)) > 10:
            continue
        p = estimate(sec, twap[start][1], end, spot, bars)
        if p is None:
            continue
        for edge in (0.10, 0.20):
            if edge not in out and p - limit * (1 + fee["rate"] * (1 - limit)) >= edge:
                out[edge] = (at, limit, qty, fee["rate"], p)
        if len(out) == 2:
            break
    return out


def account(data, edge, stress):
    events = []
    for m, orders in data:
        slug, start, book, _, _, release, winner = m
        if release and winner in ("yes", "no"):
            events.append((release, 0, slug, winner))
        if edge not in orders:
            continue
        at, limit, qty, rate, p = orders[edge]
        due = at + (1_500_000 if stress else 500_000)
        times = [r[0] for r in book]
        fill = None
        for rx, src, b, a, q in book[bisect_left(times, due) :]:
            if rx > min(due + 2 * S, start + 300 * S - 1):
                break
            if not due < src <= rx or rx - src > S:
                continue
            px = round(a + (0.01 if stress else 0), 6)
            if 0 < b < a <= px <= limit and q >= qty and px * qty >= 1:
                fees = round(qty * px * rate * (1 - px), 5)
                fill = (rx, px, fees)
            break
        events.append((at, 1, slug, (qty, limit, rate, fill, p)))
    cash = peak = 100.0
    net = dd = fees = 0.0
    held = {}
    trades = []
    counts = Counter()
    daily = defaultdict(float)
    for at, k, slug, v in sorted(events):
        if k:
            qty, limit, rate, fill, p = v
            if cash < qty * limit * (1 + rate * (1 - limit)):
                continue
            counts["orders"] += 1
            if fill is None:
                counts["no_fill"] += 1
                continue
            rx, px, fee = fill
            paid = qty * px + fee
            cash -= paid
            fees += fee
            held[slug] = dict(
                market=slug,
                signal_us=at,
                arrival_us=rx,
                price=px,
                qty=qty,
                paid=paid,
                fee=fee,
                forecast=p,
            )
        elif slug in held:
            r = held.pop(slug)
            value = r["qty"] if v == "yes" else 0
            cash += value
            gain = value - r["paid"]
            net += gain
            peak = max(peak, 100 + net)
            dd = max(dd, peak - 100 - net)
            day = (
                datetime.fromtimestamp(r["signal_us"] / S, timezone.utc)
                .date()
                .isoformat()
            )
            daily[day] += gain
            trades.append(dict(**r, winner=v, pnl=gain, settled_us=at))
    assert abs(cash + sum(r["paid"] for r in held.values()) - 100 - net) < 1e-6
    return dict(
        net=round(net, 5),
        fees=round(fees, 5),
        worst=round(cash - 100, 5),
        open=len(held),
        cash=round(cash, 5),
        settled=len(trades),
        wins=sum(t["winner"] == "yes" for t in trades),
        drawdown=round(dd, 5),
        counts=dict(counts),
        daily=dict(daily),
        records=trades,
    )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("stage", choices=("train", "test", "october"))
    stage = p.parse_args().stage
    if stage == "train":
        levels = (0.10, 0.20)
        dates = ["2026-08-14", "2026-08-15"]
    else:
        choice = json.loads((HERE / "train.json").read_text())["choice"]
        if choice is None:
            raise SystemExit("No eligible training rule")
        levels = [choice]
        dates = (
            ["2026-10-18"]
            if stage == "october"
            else [f"2026-08-{d}" for d in (16, 17, 18)]
        )
    data = []
    for day in dates:
        spot, twap = feed(day)
        bars = lead.candles(day)
        markets = lead.october() if stage == "october" else lead.pm.day_data(day)
        for m in markets:
            data.append((m, signal(m, spot, twap, bars)))
    trials = {str(e): [account(data, e, s) for s in (False, True)] for e in levels}
    eligible = [
        e
        for e in levels
        if all(s["settled"] >= 10 and s["worst"] > 0 for s in trials[str(e)])
    ]
    best = (
        max(eligible, key=lambda e: min(s["worst"] for s in trials[str(e)]))
        if eligible
        else None
    )
    (HERE / (stage + ".json")).write_text(
        json.dumps(dict(choice=best, trials=trials), indent=2) + "\n"
    )
    for e, sims in trials.items():
        print(e, [{k: v for k, v in s.items() if k != "records"} for s in sims])


if __name__ == "__main__":
    main()
