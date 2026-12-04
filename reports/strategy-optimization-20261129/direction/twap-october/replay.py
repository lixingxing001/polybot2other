"""Replay complete BTC 5m CLOB snapshots on UTC 2026-10-18.

From repository root: PYTHONPATH=src:scripts python3.11 reports/strategy-optimization-20261129/direction/twap-october/replay.py
"""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
from contextlib import closing
import csv
from datetime import datetime, UTC
from decimal import Decimal
import gzip
import hashlib
import json
import math
from pathlib import Path

from polybot2other.split_direction import MAX_AGE_MS
from polybot2other.split_ledger import BOOK_AGE_MS, book_time_valid
from polybot2other.twap_feed import MINUTE, SIGMA_CHANGES, check_rule, forecast
from polybot2other.twap_ledger import SCALE, TwapLedger
from replay_twap import entry_comparison

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
ARCHIVE = ROOT / "data/backtest-cache/outcometick/polymarket-data-samples/data"
DATE = "2026-10-18"
START = int(datetime.fromisoformat(DATE).replace(tzinfo=UTC).timestamp())
END = START + 86400
PERIOD = 3000


def unique(name):
    path, = ARCHIVE.rglob(f"{name}-{DATE}.*.gz")
    return path


def read_oracle(path, require_server_time=False):
    ticks = []
    with gzip.open(path, "rt") as f:
        for row in csv.DictReader(f):
            stamp, received = int(row["feed_ts_ms"]), int(row["recv_ms"])
            price = float(row["value"])
            if ticks and stamp <= ticks[-1][0]:
                raise ValueError("Unordered Chainlink ticks")
            if not (stamp > 0 and received > 0 and price > 0):
                raise ValueError("Invalid Chainlink report clocks or price")
            ticks.append((stamp, price, received, bool(require_server_time and not row["server_ts_ms"])))
    return ticks


def metadata(path):
    markets, settlements = {}, []
    with gzip.open(path, "rt") as stream:
        for line in stream:
            m = json.loads(line)
            raw = m["raw"]
            start, end, slug = m["start_sec"], m["end_sec"], m["slug"]
            if not START <= start < END:
                continue
            check_rule(raw)
            assert slug == f"btc-updown-5m-{start}" and start % 300 == 0 and end == start + 300
            assert m["asset"].lower() == "btc" and m["interval_sec"] == 300
            assert m["condition_id"] == raw["conditionId"] and m["token_ids"] == json.loads(raw["clobTokenIds"])
            assert json.loads(raw["outcomes"]) == ["Up","Down"] and raw["feesEnabled"]
            fee = raw["feeSchedule"]
            assert fee["exponent"] == 1 and fee["rate"] == .07 and fee["takerOnly"]
            markets[slug] = dict(slug=slug, start=start, end=end, condition=m["condition_id"],
                                 up=m["token_ids"][0], down=m["token_ids"][1], fee=fee["rate"],
                                 minimum=float(raw["orderMinSize"]),
                                 strike=float(Decimal(m["strike_value"])/10**18) if m["strike_value"] else None)
            if m["resolved"] and raw.get("umaResolutionStatus") == "resolved":
                assert m["outcome_prices"] in (["1","0"], ["0","1"])
                winner = "Up" if m["outcome_prices"][0] == "1" else "Down"
                # The archive has official market states, but no CLOB resolution receipt stream.
                at = math.ceil(max(datetime.fromisoformat(raw[k]).timestamp() for k in ("updatedAt","closedTime"))*1000)
                assert at >= end*1000
                settlements.append((at, 1, slug, winner))
    return markets, settlements


def read_books(path):
    previous = 0
    with gzip.open(path, "rt") as stream:
        for line in stream:
            row = json.loads(line)
            received = int(row["recv_ms"])
            if received < previous:
                raise ValueError("CLOB arrival order changed")
            previous = received
            yield received, row


def make_book(row, market):
    b = row["payload"]
    bids = [(v["price"], v["size"]) for v in b["bids"]]
    asks = [(v["price"], v["size"]) for v in b["asks"]]
    if b.get("tick_size"):
        tick = float(b["tick_size"])
    else:
        # No synthetic price: this is only the validation grid for observed levels.
        precision = max((len(p.split(".")[1].rstrip("0")) if "." in p else 0 for p, _ in bids+asks), default=0)
        tick = 10 ** -max(2, precision)
    return dict(bids=bids, asks=asks, source_ms=row["event_ts_ms"], received_ms=row["recv_ms"],
                tick=tick, min_size=market["minimum"], fee_rate=market["fee"])


def replay(require_server_time=False):
    files = [unique("BTC-5m-markets"), unique("BTC-5m-book"), unique("BTCUSD-prices"), unique("BTCUSD-twap60s-prices")]
    markets, settlements = metadata(files[0])
    spot = read_oracle(files[2], require_server_time)
    times = [t[0] for t in spot]
    opening = {t[0]: t for t in read_oracle(files[3])}
    agenda = sorted(settlements + [(at, 0, slug, None) for slug, m in markets.items()
                                  for at in range(m["start"]*1000, m["end"]*1000, PERIOD)])
    stats, missing = Counter(), Counter()
    with closing(TwapLedger(":memory:")) as ledger:
        frames = read_books(files[1])
        next_frame = next(frames, None)
        # Each CLOB update is visible only after receipt. Both tokens must share a source stamp.
        pending = {}
        model_markets, book_markets = set(), set()
        for at, kind, slug, winner in agenda:
            m = markets[slug]
            if kind:
                ledger.settle(m, winner, at)
                continue
            stats["decisions"] += 1
            while next_frame and next_frame[0] <= at:
                recv, row = next_frame
                next_frame = next(frames, None)
                stats["seen_book_messages"] += 1
                stamp = row["event_ts_ms"]
                if row["slug"] != slug or stamp < m["start"]*1000 or stamp < at-BOOK_AGE_MS:
                    continue
                payload = row["payload"]
                token = row["asset_id"]
                assert token == payload["asset_id"] and stamp == int(payload["timestamp"])
                assert row["event_type"] == payload["event_type"] == "book"
                if payload["market"] != m["condition"] or token not in (m["up"],m["down"]):
                    raise ValueError("Book identity mismatch")
                sides = pending.setdefault((slug,stamp), {})
                sides[token] = row
            pending = {key: value for key,value in pending.items() if key[0] == slug and key[1] >= at-BOOK_AGE_MS}
            # Use the newest paired snapshot known at this fixed clock; never combine timestamps.
            paired = [(stamp, sides) for (_,stamp),sides in pending.items() if len(sides)==2 and stamp<=at]
            books = {}
            if paired:
                _, pair = max(paired, key=lambda item: item[0])
                for token,row in pair.items():
                    if not row["payload"]["bids"] or not row["payload"]["asks"]:
                        break
                    book = make_book(row, m)
                    if not book_time_valid(book, at):
                        break
                    books[token] = book
            if len(books) == 2:
                book_markets.add(slug)
                stats["paired_frames"] += 1
                if at >= m["end"]*1000-10000:
                    stats["paired_final_10s"] += 1
            op = opening.get(m["start"]*1000)
            model = {"reason":"开盘 TWAP 或 strike 缺失、未到达或不一致"}
            if op and op[2] <= at and m["strike"] is not None and abs(op[1]-m["strike"])<=.01:
                lo = bisect_left(times, at-(SIGMA_CHANGES+1)*MINUTE-2*MAX_AGE_MS)
                hi = bisect_right(times, at)
                model = forecast(op[1], m["end"], at, spot[lo:hi])
            if "p_up" in model:
                model_markets.add(slug)
                stats["model_frames"] += 1
                if len(books)==2:
                    stats["model_and_paired"] += 1
            else:
                missing[model["reason"]] += 1
            ledger.observe(m, books, model, at)
        frames.close()
        snap = ledger.snapshot(agenda[-1][0])
        account = snap["account"]
        comparison, daily = entry_comparison(ledger, settlements)
        peak = realized = drawdown = final_buys = final_sells = 0
        for r in ledger.db.execute("SELECT * FROM trades ORDER BY at_ms,id"):
            realized += r["pnl"] or 0
            peak = max(peak, realized)
            drawdown = max(drawdown,peak-realized)
            if r["action"] in ("BUY","SELL") and r["at_ms"] >= markets[r["slug"]]["end"]*1000-10000:
                final_buys += r["action"] == "BUY"
                final_sells += r["action"] == "SELL"
        assert abs(account["cash"]+account["basis"]-account["initial"]-realized/SCALE)<.000001
        return dict(utc_date=DATE,require_spot_server_time=require_server_time,markets=len(markets),priced_markets=len(book_markets),model_markets=len(model_markets),
            official_resolutions=len(settlements), last_settlement_time_utc=datetime.fromtimestamp(
                max(row[0] for row in settlements)/1000,UTC).isoformat(), counts=stats, model_skips=missing,
            account=account,rules=snap["rules"],max_realized_drawdown=drawdown/SCALE,
            open_positions=len(snap["positions"]),final_10s_buys=final_buys,final_10s_sells=final_sells,
            comparison=comparison, pnl_by_entry_day_beijing=daily,
            input_sha256={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in files})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-server-time", action="store_true",
                        help="Omit current oracle reports without a server publication timestamp; still use them as history")
    args = parser.parse_args()
    output = json.dumps(replay(args.require_server_time), indent=2, ensure_ascii=False, allow_nan=False)
    filename = "server-time-sensitivity.json" if args.require_server_time else "result.json"
    (HERE/filename).write_text(output+"\n", encoding="utf-8")
    print(output)
