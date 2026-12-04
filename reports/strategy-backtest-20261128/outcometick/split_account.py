"""Replay the actual SplitLedger on both archived tokens, before and after opening.

Use raw OutcomeTick full snapshots and trade prints at their local receive times.
Run on a UTC calendar day, polling on a fixed three-second grid. A stale or
missing full snapshot has the same freshness guard as in the deployed worker.
"""

import argparse
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
import csv
import gzip
import heapq
import json
from pathlib import Path
import sqlite3
import tempfile

from polybot2other.split_ledger import SplitLedger, SCALE
from polybot2other.split_paper import POLL_SECONDS

POLL = POLL_SECONDS * 1000


def rows(archive, day, dataset):
    files = list(archive.rglob(f"BTC-5m-{dataset}-{day}.jsonl.gz"))
    if len(files) != 1:
        raise ValueError(f"expected one {dataset} file, found {len(files)}")
    with gzip.open(files[0], "rb") as source:
        for line in source:
            yield json.loads(line)


def load_markets(archive, day, start):
    markets, tokens, settlement = {}, {}, []
    for r in rows(archive, day, "markets"):
        begin = r["start_sec"] * 1000
        if not start <= begin < start + 86_400_000:
            continue
        raw = r["raw"]
        if (
            json.loads(raw["outcomes"]) != ["Up", "Down"]
            or json.loads(raw["clobTokenIds"]) != r["token_ids"]
        ):
            raise ValueError("unrecognized outcome-token mapping")
        up, down = r["token_ids"]
        fee = raw["feeSchedule"]
        if not raw["feesEnabled"] or fee["exponent"] != 1:
            raise ValueError("unrecognized historical fee schedule")
        m = dict(
            start=r["start_sec"],
            end=r["end_sec"],
            slug=r["slug"],
            condition=r["condition_id"],
            up=up,
            down=down,
            fee_rate=fee["rate"],
            tick=raw["orderPriceMinTickSize"],
            min_size=raw["orderMinSize"],
        )
        markets[begin] = m
        tokens[up] = tokens[down] = m
        if (
            r["resolved"]
            and r["outcome_prices"] in (["1", "0"], ["0", "1"])
            and raw.get("closedTime")
        ):
            close = int(datetime.fromisoformat(raw["closedTime"]).timestamp() * 1000)
            if close >= r["end_sec"] * 1000:
                heapq.heappush(
                    settlement,
                    (
                        close,
                        r["slug"],
                        "Up" if r["outcome_prices"][0] == "1" else "Down",
                    ),
                )
    return markets, tokens, settlement


def index_frames(db, archive, day, tokens, phase):
    db.execute(
        "create table evidence(poll integer,rx integer,source integer,token text,kind text,payload blob)"
    )
    latest = {}
    with db:
        for kind in ("book", "last_trade_price"):
            batch = []
            for r in rows(archive, day, kind):
                token, rx, ts = r["asset_id"], r["recv_ms"], r["event_ts_ms"]
                market = tokens.get(token)
                if (
                    not market
                    or not (market["start"] - 300) * 1000 <= rx < market["end"] * 1000
                ):
                    continue
                p = r["payload"]
                if p.get("market") != market["condition"] or p.get("asset_id") != token:
                    raise ValueError("market identity differs")
                if kind == "book":
                    body = [p["bids"], p["asks"]]
                else:
                    if (
                        p.get("side") != "BUY"
                        or not 0.8 <= float(p["price"]) < 1
                        or not p.get("transaction_hash")
                    ):
                        continue
                    body = [p["transaction_hash"], p["price"], p["size"]]
                poll = ((max(rx, ts) - phase + POLL - 1) // POLL) * POLL + phase
                if kind == "book" and poll - ts > 3000:
                    continue
                if kind == "book":
                    # Only the last received complete snapshot is visible at each poll.
                    if latest.get((token, poll), -1) > rx:
                        continue
                    latest[token, poll] = rx
                batch.append(
                    (poll, rx, ts, token, kind, json.dumps(body, separators=(",", ":")))
                )
                if len(batch) >= 1000:
                    db.executemany("insert into evidence values(?,?,?,?,?,?)", batch)
                    batch.clear()
            db.executemany("insert into evidence values(?,?,?,?,?,?)", batch)
    db.execute("create index evidence_time on evidence(poll,rx,source)")
    return iter(db.execute("select * from evidence order by poll,rx,source"))


def replay(archive, day, output, phase, hold_remainder):
    if not 0 <= phase < POLL:
        raise ValueError("poll phase must be within one polling period")
    start = int(
        datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000
    )
    end = start + 86_400_000
    markets, tokens, due = load_markets(archive, day, start)
    ledger = SplitLedger(":memory:", start_ms=start)
    ledger.set_paper_limit("10")
    if hold_remainder:
        # Existing version boundary for _recover. Only the split arm is replayed.
        ledger.risk_from = end // 1000 + 1
    with tempfile.TemporaryDirectory() as tmp:
        db = sqlite3.connect(Path(tmp) / "ticks.db")
        events = index_frames(db, archive, day, tokens, phase)
        ev = next(events, None)
        books, prints, coverage = {}, defaultdict(deque), defaultdict(set)
        for now in range(start + phase, end, POLL):
            while due and due[0][0] <= now:
                at, slug, winner = heapq.heappop(due)
                ledger.settle(slug, winner, at)
            while ev and ev[0] <= now:
                _, rx, ts, token, kind, encoded = ev
                m = tokens[token]
                if kind == "book":
                    bids, asks = json.loads(encoded)
                    books[token] = dict(
                        bids=[(r["price"], r["size"]) for r in bids],
                        asks=[(r["price"], r["size"]) for r in asks],
                        source_ms=ts,
                        received_ms=rx,
                        tick=m["tick"],
                        min_size=m["min_size"],
                        fee_rate=m["fee_rate"],
                    )
                    if now < m["start"] * 1000:
                        coverage[m["slug"]].add(token)
                else:
                    tx, price, size = json.loads(encoded)
                    prints[m["slug"]].append(
                        dict(
                            key="|".join([tx, token, str(ts), price, size]),
                            token=token,
                            at_ms=ts,
                            price=price,
                            size=size,
                            side="BUY",
                        )
                    )
                ev = next(events, None)
            active = now // 300000 * 300000
            for period in (active, active + 300000):
                m = markets.get(period)
                if not m:
                    continue
                tape = prints[m["slug"]]
                while tape and tape[0]["at_ms"] < now - 30000:
                    tape.popleft()
                ledger.process(m, books, tape, None, now)
        db.close()
    # Delayed official releases are terminal cash flows only. No new trades after the window.
    while due:
        at, slug, winner = heapq.heappop(due)
        ledger.settle(slug, winner, at)
    actions = dict(
        ledger.db.execute(
            "select action,count(*) from log where arm='split' group by action"
        )
    )
    entries = ledger.db.execute("""select m.start,m.slug,l.gross as stake,r.settled_ms,r.pnl,r.fees,r.fills
             from markets m join log l on l.slug=m.slug and l.arm='split' and l.action='SPLIT'
             left join results r on m.slug=r.slug and r.arm='split' order by m.start""").fetchall()
    output.mkdir(parents=True, exist_ok=True)
    with (output / "production-split-markets.csv").open("w") as f:
        wr = csv.writer(f)
        wr.writerow(
            [
                "start_unix",
                "slug",
                "stake_usd",
                "settled_ms",
                "net_usd",
                "fees_usd",
                "sell_fills",
            ]
        )
        for row in entries:
            wr.writerow(
                [
                    row[0],
                    row[1],
                    row[2] / SCALE,
                    row[3],
                    None if row[4] is None else row[4] / SCALE,
                    None if row[5] is None else row[5] / SCALE,
                    row[6],
                ]
            )
    reasons = Counter(
        row[0].split("（")[0]
        for row in ledger.db.execute(
            "select reason from log where arm='split' and action='SKIP'"
        )
    )
    results = sorted((row for row in entries if row[3] is not None), key=lambda r: r[3])
    equity = peak = 100
    dd = 0
    for row in results:
        equity += row[4] / SCALE
        peak = max(peak, equity)
        dd = max(dd, peak - equity)
    cash = (
        ledger.db.execute("select cash from accounts where arm='split'").fetchone()[0]
        / SCALE
    )
    cohorts = {}
    for count, n, pnl in ledger.db.execute("""
        WITH sales AS (
          SELECT slug, COUNT(DISTINCT side) AS sides
          FROM log WHERE arm='split' AND action='SELL' AND key IS NOT NULL GROUP BY slug)
        SELECT coalesce(sides,0),count(*),sum(r.pnl) FROM results r
        LEFT JOIN sales USING(slug) WHERE arm='split' GROUP BY coalesce(sides,0)
    """):
        cohorts[str(count)] = dict(markets=n, net_usd=pnl / SCALE)
    summary = dict(
        maker_sides_with_any_sale=cohorts,
        recovery_enabled=not hold_remainder,
        day_utc=day,
        poll_phase_ms=phase,
        markets=len(markets),
        preopen_both_token_snapshots=sum(len(v) == 2 for v in coverage.values()),
        starting_cash_usd=100,
        limit_usd=10,
        entered=len(entries),
        settled=len(results),
        winning=sum(r[4] > 0 for r in results),
        losing=sum(r[4] < 0 for r in results),
        flat=sum(r[4] == 0 for r in results),
        net_usd=round(equity - 100, 6),
        fees_usd=sum(r[5] for r in results) / SCALE,
        ending_cash_usd=cash,
        max_settled_drawdown_usd=round(dd, 6),
        actions=actions,
        recorded_skip_reasons=reasons,
    )
    (output / "production-split.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
    )
    print(json.dumps(summary, ensure_ascii=False))
    ledger.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archive", type=Path)
    p.add_argument("--day", default="2026-10-18")
    p.add_argument("--output", type=Path, default=Path(__file__).parent)
    p.add_argument("--phase-ms", type=int, default=0)
    p.add_argument(
        "--hold-remainder",
        action="store_true",
        help="control: disable early recovery only",
    )
    args = p.parse_args()
    replay(args.archive, args.day, args.output, args.phase_ms, args.hold_remainder)
