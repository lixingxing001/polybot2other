"""Run the frozen pair rules in independent funded Paper accounts; release cash after resolution."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
import gzip
import hashlib
import heapq
import json

from prepare import HERE, POLICY, paths, timestamp
from polybot2other.btc_nested_pair import (
    Ask, covered_sides, fill_leg, middle_lower_bound, order_at_asks, size_single_leg, widen_covered_limits,
)
from polybot2other.tail_market import SCALE, units

STARTING = POLICY["cash_usd"] * SCALE
CAP = POLICY["max_pair_spend_including_fees_usd"] * SCALE
SIDES = ("Up", "Down")


def read_pairs(hour):
    _, folder = paths(hour)
    with gzip.open(folder / "pairs.json.gz", "rt") as f:
        return json.load(f)


def day(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).date().isoformat()


def fit():
    start, end = map(timestamp, POLICY["calendar_utc"]["calibration"])
    by_day = defaultdict(lambda: defaultdict(list))
    for hour in range(start, end, 3600):
        for p in read_pairs(hour):
            a, b = p["contracts"]
            if max(a["closed"], b["closed"])+60 >= end or a["final"] != b["final"]:
                continue
            for left, (center, scale) in p["model"].items():
                by_day[day(a["start"])][left].append((b["final"]-center)/scale)
    assert len(by_day) == 2
    result = {d: {k: sorted(values) for k, values in estimates.items()} for d, estimates in sorted(by_day.items())}
    blob = json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
    filename = HERE / "training-errors.json.gz"
    if filename.exists():
        assert gzip.decompress(filename.read_bytes()) == blob
    else:
        filename.write_bytes(gzip.compress(blob, mtime=0))
    print("Frozen daily training samples", [sorted(set(map(len, v.values()))) for v in result.values()])


def current_book(frame, contract_index, side, now):
    if not frame or not frame[contract_index]:
        return None
    b = frame[contract_index][SIDES.index(side)]
    if not b or not 0 <= now-b[5] <= 3000 or not 0 <= now-b[6] <= 3000:
        return None
    assert 0 < b[0] < b[2] < 1 and b[8][0] == b[2:4]
    return b


def offer(row, side, book):
    price = units(book[2])
    tick = units(book[7])
    if tick <= 0 or price % tick:
        return None
    return Ask(row["tokens"][SIDES.index(side)], price, book[3], row["minimum"],
               Decimal(str(row["rate"])), book[5])


def first_intent(p, rule, depth, available, training):
    openings = p["openings"]
    if not all(openings):
        return None
    rows = p["contracts"]
    end = rows[0]["end"]
    frames = {t: (a,b) for t,a,b in p["frames"]}
    low, high = sorted(t[1] for t in openings)
    sides = covered_sides(openings[0][1], openings[1][1])
    opening_receipt = max(max(t[0], t[2]) for t in openings)
    for left in (range(120,14,-5) if rule == "middle" else range(295,7,-1)):
        now = (end-left)*1000
        if now < opening_receipt:
            continue
        pair = [current_book(frames.get(now), i, side, now) for i,side in enumerate(sides)]
        if not all(pair):
            continue
        middle = None
        cap = .99
        if rule == "middle":
            projection = p["model"].get(str(left))
            if not projection:
                continue
            middle = middle_lower_bound([d.get(str(left),[]) for d in training.values()],
                                        low, high, *projection)
            if middle is None:
                continue
            cap = 1 + middle - .03
        quotes = [offer(row,side,book) for row,side,book in zip(rows,sides,pair)]
        if not all(quotes):
            continue
        order = order_at_asks(quotes, cap, min(available, CAP), depth)
        if order:
            if rule == "flex":
                order = widen_covered_limits(order, [units(b[7]) for b in pair], min(available,CAP), depth)
                if order is None:
                    return None
            return now, sides, frames, order, middle
    return None


def check_arrival(leg, b, qty, reserve, sent, fraction):
    if not b or b[5] <= max(sent, leg.source_ms) or b[6] <= sent:
        return "unknown", 0, 0
    if leg.price % units(b[7]):
        return "unknown", 0, 0
    fill = fill_leg(leg, qty, reserve, b[8], fraction)
    return ("filled", *fill) if fill else ("unfilled", 0, 0)


class Account:
    def __init__(self, rule, execution):
        self.rule = rule
        self.execution = POLICY[execution]
        self.cash = STARTING
        self.releases = []
        self.trades = []
        self.rounds = 0

    def release(self, through):
        while self.releases and self.releases[0][0] <= through:
            _, returned = heapq.heappop(self.releases)
            self.cash += returned

    def evaluate(self, p, training):
        self.rounds += 1
        rows = p["contracts"]
        self.release(rows[1]["start"])
        fraction = self.execution["depth_fraction"]
        intent = first_intent(p, self.rule, fraction, self.cash, training)
        if not intent:
            return
        sent, sides, frames, order, prob = intent
        self.release(sent/1000)
        qty, quotes, reserves = order.shares, order.quotes, order.reserves
        if self.rule == "lag15":
            single = size_single_leg(quotes[0],min(self.cash,CAP),fraction)
            if not single:
                return
            qty, one_reserve = single
            quotes, reserves = quotes[:1], (one_reserve,)
        reserved = sum(reserves)
        assert 0 < reserved <= min(CAP, self.cash)
        self.cash -= reserved
        arrival = sent + self.execution["latency_seconds"]*1000
        legs = []
        for i,(row, side, quote, reserve) in enumerate(zip(rows,sides,quotes,reserves)):
            b = current_book(frames.get(arrival), i, side, arrival)
            status, cost, fee = check_arrival(quote, b, qty, reserve, sent, fraction)
            wins = row["winner"] == SIDES.index(side)
            pnl = (qty*SCALE*wins-cost) if status == "filled" else 0
            worst = -reserve if status == "unknown" and not wins else pnl
            legs.append(dict(market=row["condition"], token=quote.token, side=side, limit=quote.price,
                             status=status, spent=cost, fee=fee, net=pnl, lower=worst, reserve=reserve,
                             won=wins, settled=row["closed"]+60))
        lower = sum(x["lower"] for x in legs)
        assert reserved+lower >= 0
        heapq.heappush(self.releases,(max(x["settled"] for x in legs),reserved+lower))
        self.trades.append(dict(end=rows[0]["end"], sent=sent, arrival=arrival, shares=qty,
                                middle_lower=prob, legs=legs))

    def summary(self):
        self.release(float("inf"))
        counts = Counter()
        by_date = defaultdict(int)
        events, lower_events = defaultdict(int), defaultdict(int)
        fees = unknown_reserves = matched_pnl = one_leg_pnl = 0
        for order in self.trades:
            legs = order["legs"]
            statuses = Counter(x["status"] for x in legs)
            pnl = sum(x["net"] for x in legs)
            counts["fills"] += statuses["filled"]
            counts["rounds_with_fills"] += statuses["filled"] > 0
            counts["both_filled"] += statuses["filled"] == 2
            counts["single_observed"] += statuses["filled"] == 1
            counts["unknown_legs"] += statuses["unknown"]
            counts["winning_rounds"] += pnl > 0
            if statuses["filled"] == 2:
                matched_pnl += pnl
            elif statuses["filled"] == 1:
                one_leg_pnl += pnl
            for x in legs:
                events[x["settled"]] += x["net"]
                lower_events[x["settled"]] += x["lower"]
                by_date[day(order["sent"]/1000)] += x["lower"]
                fees += x["fee"]
                if x["status"] == "unknown":
                    unknown_reserves += x["reserve"]
        def drawdown(values):
            balance = peak = draw = 0
            for _, n in sorted(values.items()):
                balance += n
                peak = max(peak,balance)
                draw = max(draw,peak-balance)
            return draw / SCALE
        net, floor = sum(events.values()), sum(lower_events.values())
        assert self.cash == STARTING + floor and floor <= net
        return dict(rounds=self.rounds, intents=len(self.trades),
            fills=counts["fills"], rounds_with_fills=counts["rounds_with_fills"],
            both_filled=counts["both_filled"], single_observed=counts["single_observed"],
            both_filled_net=matched_pnl/SCALE, single_observed_net=one_leg_pnl/SCALE,
            winning_rounds=counts["winning_rounds"], unknown_legs=counts["unknown_legs"],
            max_unknown_spend=unknown_reserves/SCALE, net=net/SCALE, lower_net=floor/SCALE,
            fees=fees/SCALE, ending_cash=(STARTING+net)/SCALE, lower_ending_cash=self.cash/SCALE,
            max_realized_drawdown=drawdown(events), lower_scenario_drawdown=drawdown(lower_events),
            lower_pnl_by_entry_day={d:n/SCALE for d,n in sorted(by_date.items())},
            lower_without_best_day=(floor-max(by_date.values(),default=0))/SCALE)


def section_config(section):
    if section.startswith("direction-"):
        key = section.removeprefix("direction-")
        dates, _ = section_config("execution-november" if key == "november" else key)
        return dates, ("lag15",)
    if section in ("october","execution-november","full"):
        execution = json.loads((HERE/"execution-protocol.json").read_bytes())
        if section == "full":
            return [execution["independent_check_utc"][0],POLICY["calendar_utc"]["additional"][1]], ("strict","flex")
        dates = execution["independent_check_utc"] if section == "october" else POLICY["calendar_utc"]["test"]
        return dates, ("strict", "flex")
    return POLICY["calendar_utc"][section], ("strict", "middle")


def hours_for(section):
    if section in ("full","direction-full"):
        october, _ = section_config("october")
        november = [POLICY["calendar_utc"]["calibration"][0], POLICY["calendar_utc"]["additional"][1]]
        return [h for span in (october, november) for h in range(*map(timestamp,span),3600)]
    dates, _ = section_config(section)
    return range(*map(timestamp,dates),3600)


def run(section, allow_missing):
    _, rules = section_config(section)
    hours = hours_for(section)
    training_blob = gzip.decompress((HERE/"training-errors.json.gz").read_bytes()) if "middle" in rules else b"{}"
    training = json.loads(training_blob)
    accounts = {f"{rule}_{execution}": Account(rule,execution)
                for rule in rules for execution in ("base","stress")}
    quality = Counter()
    missing = []
    for hour in hours:
        if allow_missing and not (paths(hour)[1]/"pairs.json.gz").exists():
            missing.append(datetime.fromtimestamp(hour,timezone.utc).isoformat())
            continue
        for p in read_pairs(hour):
            a,b = p["contracts"]
            quality["pairs"] += 1
            quality["both_openings_observed"] += all(p["openings"])
            quality["same_official_final"] += a["final"] == b["final"]
            quality["both_final_sides_verified"] += all(r["winner"] == (0 if r["final"]>=r["opening"] else 1)
                                                       for r in (a,b))
            if all(p["openings"]):
                sides = covered_sides(*(r[1] for r in p["openings"]))
                quality["pairs_with_observed_selected_books"] += any(
                    all(current_book((x,y), i, s, t) for i,s in enumerate(sides)) for t,x,y in p["frames"])
            for account in accounts.values():
                account.evaluate(p,training)
    result = dict(policy_sha256=hashlib.sha256((HERE/"protocol.json").read_bytes()).hexdigest(),
                  training_sha256=hashlib.sha256(training_blob).hexdigest() if training else None, expected_pairs=4*len(hours),
                  unavailable_hours=missing, quality=dict(quality),
                  accounts={key: account.summary() for key,account in accounts.items()})
    if "flex" in rules:
        result["execution_policy_sha256"] = hashlib.sha256((HERE/"execution-protocol.json").read_bytes()).hexdigest()
    if "lag15" in rules:
        result["directional_policy_sha256"] = hashlib.sha256((HERE/"directional-protocol.json").read_bytes()).hexdigest()
    (HERE/f"{section}.json").write_text(json.dumps(result,indent=2)+"\n")
    with gzip.open(HERE/f"{section}-orders.json.gz","wt") as f:
        json.dump({k:a.trades for k,a in accounts.items()},f,separators=(",",":"))
    print(section,quality,missing)
    for k,r in result["accounts"].items():
        print(k,r["rounds_with_fills"],r["net"],r["lower_net"],r["both_filled"],r["unknown_legs"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("task",choices=["fit","test","additional","october","execution-november","full",
                                         "direction-october","direction-november","direction-additional","direction-full"])
    parser.add_argument("--allow-missing",action="store_true")
    args = parser.parse_args()
    if args.task == "fit":
        fit()
    else:
        run(args.task,args.allow_missing)
