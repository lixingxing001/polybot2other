"""Public, wallet-independent event discovery and calibration from historical fills."""

from __future__ import annotations

import json
import math
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from http.client import HTTPException
from threading import Lock
from urllib.parse import quote

from .james_feed import binary_market, fees, final_payouts
from .tail_market import (
    CLOB,
    GAMMA,
    SCALE,
    TAPE,
    array,
    parse_book,
    public_json,
    timestamp,
)

CATEGORIES = (
    (2, "政治"),
    (1, "体育"),
    (100328, "经济"),
    (21, "加密"),
    (1401, "科技"),
    (74, "科学"),
    (101970, "国际"),
)
HOUR = 3600
DAY = 24 * HOUR
OPEN_PAGE_SIZE = 96
LAST_OPEN_OFFSET = 2 * OPEN_PAGE_SIZE
LOOKBACK = 180 * DAY
# A frozen scheduled-time anchor for each horizon. The preceding 60 minutes
# of genuine taker purchases are eligible, with the latest print taking priority.
HORIZONS = ((12, 6, "0–12小时"), (48, 24, "12–48小时"), (168, 96, "48–168小时"))
PRICE_BANDS = (
    (0.80, 0.90, "80–<90¢"),
    (0.90, 0.95, "90–<95¢"),
    (0.95, 0.97, "95–<97¢"),
    (0.97, 0.99, "97–<99¢"),
    (0.99, 1.0, "99–<100¢"),
)
Z = 1.6448536269514722
MIN_EVENTS = 20
MIN_WEEKS = 3
FOCUS_SAMPLE_LIMIT = 10_000
EDGE = 0.002
REMOTE_ERRORS = (OSError, HTTPException, ValueError, KeyError, TypeError)


def utc(seconds):
    return datetime.fromtimestamp(seconds, UTC)


def price_band(price):
    return next((label for lo, hi, label in PRICE_BANDS if lo <= price < hi), None)


def horizon_band(seconds):
    if seconds > 0:
        return next((label for hi, _, label in HORIZONS if seconds <= hi * HOUR), None)
    return None


def lower_bound(wins, count):
    p = wins / count
    w = Z * Z / count
    return (p + w / 2 - Z * math.sqrt((p * (1 - p) + w / 4) / count)) / (1 + w)


def minimum_samples(entry_price):
    """Fewest independent events if every outcome wins, including the existing count floor."""
    if entry_price is None or not math.isfinite(entry_price) or not 0 < entry_price < 1:
        return None
    target = Decimal(str(entry_price)) + Decimal(str(EDGE))
    if target >= 1:
        return None
    # With n wins out of n the one-sided Wilson lower bound is n/(n + z²).
    # Equality with our price plus edge is a skip, hence floor(..) + 1.
    needed = Decimal(str(Z)) ** 2 * target / (1 - target)
    return max(MIN_EVENTS, int(needed) + 1)


def normalize(raw, category):
    market = binary_market(raw, raw["slug"], raw["conditionId"].lower(), [])
    if set(market["outcomes"]) != {"Yes", "No"}:
        raise ValueError("只研究明确的 Yes/No 事件")
    indicative = list(map(float, array(raw["outcomePrices"])))
    if len(indicative) != 2 or not all(0 <= p <= 1 for p in indicative):
        raise ValueError("官方参考价格式无效")
    return {
        **market,
        "category": category,
        "feesEnabled": raw.get("feesEnabled"),
        "indicative": indicative,
    }


def schedule(raw, category, now):
    market = normalize(raw, category)
    payouts = final_payouts(raw, market)
    if not payouts or set(payouts.values()) != {0.0, 1.0} or not raw.get("closedTime"):
        return None
    opened = raw.get("acceptingOrdersTimestamp") or raw.get("startDate")
    if not opened:
        return None
    closed = timestamp(raw["closedTime"])
    # Deliberately date labels at collection (a resolved response seen by this
    # process), not at an estimated release time before official confirmation.
    if closed > now or closed < now - LOOKBACK:
        return None
    market.update(
        opened=timestamp(opened), closed=closed, payouts=payouts, verified_at=now
    )
    if not any(
        market["opened"] <= market["end"] - h * HOUR < closed for _, h, _ in HORIZONS
    ):
        return None
    return market


def collect_page(market, page, best):
    """Advance a descending tape walk. Ignore prints outside each fixed window."""
    tokens = market["tokens"]
    prev = float("inf")
    best = dict(best)
    for r in page["data"]:
        at = int(r["timestamp"])
        token = str(r["token_id"])
        price = float(r["price"])
        if (
            at > prev
            or str(r["condition_id"]).lower() != market["condition"]
            or token not in tokens
            or r["outcome"] != market["outcomes"][tokens.index(token)]
            or r["side"] != "BUY"
            or not 0 < price <= 1
            or not float(r["size"]) > 0
        ):
            raise ValueError("历史成交与事件、时间顺序或方向不符")
        prev = at
        for _, hours, _ in HORIZONS:
            anchor = market["end"] - hours * HOUR
            if (
                not market["opened"] <= at <= anchor < market["closed"]
                or at < anchor - HOUR
            ):
                continue
            key = f"{token}/{hours}"
            # Lexical tie breaker only uses data known at the observation time;
            # it also makes overlapping pages independent of DB arrival order.
            tx = str(r["transaction_hash"])
            existing = best.get(key)
            if not existing or (-at, tx, price) < (
                -existing[0],
                existing[1],
                existing[2],
            ):
                best[key] = [at, tx, price]
    pagination = page["pagination"]
    done = pagination["has_more"] is False or prev < market["end"] - 97 * HOUR
    cursor = pagination.get("next_cursor")
    if not done and (not cursor or not page["data"]):
        raise ValueError("公开历史成交流游标不连续")
    return best, cursor, done, prev


def points(market, best, cutoff):
    result = []
    for key, (at, tx, px) in best.items():
        # If a page stopped midway through a block, tie-break against the
        # remaining rows before exposing the observation to the estimator.
        if at <= cutoff or price_band(px) is None:
            continue
        token, hours = key.split("/")
        anchor = market["end"] - int(hours) * HOUR
        result.append(
            {
                "condition": market["condition"],
                "event": market["event"],
                "category": market["category"],
                "side": market["outcomes"][market["tokens"].index(token)],
                "token": token,
                "at": at,
                "anchor": anchor,
                "tx": tx,
                "price": px,
                "win": market["payouts"][token] == 1,
                "closed": market["closed"],
                "verified_at": market["verified_at"],
                "horizon_band": horizon_band(int(hours) * HOUR),
                "price_band": price_band(px),
            }
        )
    return result


class IndependentEventFeed:
    def __init__(self, cache_path=None):
        self.db = sqlite3.connect(
            cache_path or ":memory:", check_same_thread=False, timeout=10
        )
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS event_state (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS event_jobs (
                category TEXT, event TEXT, market TEXT NOT NULL, cursor TEXT, best TEXT NOT NULL,
                last_run INTEGER NOT NULL, done INTEGER NOT NULL, cutoff INTEGER NOT NULL,
                PRIMARY KEY(category,event));
        """)
        self.discovery_errors = []
        self.last_event_scan = {}
        self.last_market_scan = {}
        self.next_open_category = 0
        self.open_offsets = {}
        self.history_errors = []
        self.history_focus = {}
        self.fee_cache = {}
        self.fee_lock = Lock()
        self.history_lock = Lock()

    def close(self):
        self.db.close()

    def _catalog(self, category, closed, start, end, offset=0):
        tag, _name = category
        params = {
            "tag_id": tag,
            "closed": str(closed).lower(),
            "limit": OPEN_PAGE_SIZE if not closed else 64,
            "order": "id" if closed else "volume24hr",
            "ascending": str(closed).lower(),
            "offset": offset,
            "end_date_min": utc(start).isoformat(),
            "end_date_max": utc(end).isoformat(),
        }
        if not closed:
            params["active"] = "true"
        rows = public_json(GAMMA + "/markets", params)
        if not isinstance(rows, list):
            raise TypeError("官方市场目录格式无效")
        return rows

    def _open_page(self, category, now, offset=0):
        # Strip Gamma's nested descriptions, tags and event payloads inside the
        # fetch worker. Other completed futures retain only normalized candidates.
        rows = self._catalog(category, False, now, now + 7 * DAY, offset)
        markets = []
        for raw in rows:
            if (not isinstance(raw, dict) or raw.get("acceptingOrders") is not True
                    or raw.get("closed") is not False):
                continue
            try:
                market = normalize(raw, category[1])
            except (KeyError, ValueError, TypeError):
                continue
            if now < market["end"] <= now + 7 * DAY:
                markets.append(market)
        return len(rows), markets

    def discover(self, now):
        owners, available, full_pages = {}, {}, set()
        errors = []
        with ThreadPoolExecutor(max_workers=3) as pool:
            calls = [(cat, pool.submit(self._open_page, cat, now)) for cat in CATEGORIES]
            for cat, future in calls:
                name = cat[1]
                try:
                    size, markets = future.result()
                except REMOTE_ERRORS as exc:
                    errors.append(f"{name} · {exc}")
                    continue
                # The first category carrying a parent owns its calibration group.
                available[name] = [m for m in markets if owners.setdefault(m["event"], name) == name]
                if size >= OPEN_PAGE_SIZE:
                    full_pages.add(name)
                else:
                    self.open_offsets.pop(name, None)
        if not available:
            self.discovery_errors = errors
            raise ValueError("官方市场目录读取失败 · " + "; ".join(errors)[:160])

        extra_conditions = set()
        for step in range(len(CATEGORIES)):
            index = (self.next_open_category + step) % len(CATEGORIES)
            cat = CATEGORIES[index]
            name = cat[1]
            if name not in full_pages:
                continue
            self.next_open_category = (index + 1) % len(CATEGORIES)
            offset = self.open_offsets.get(name, OPEN_PAGE_SIZE)
            try:
                size, extra = self._open_page(cat, now, offset)
            except REMOTE_ERRORS as exc:
                errors.append(f"{name} 第 {offset // OPEN_PAGE_SIZE + 1} 页 · {exc}")
            else:
                next_page = size >= OPEN_PAGE_SIZE and offset < LAST_OPEN_OFFSET
                self.open_offsets[name] = offset + OPEN_PAGE_SIZE if next_page else OPEN_PAGE_SIZE
                conditions = {m["condition"] for m in available[name]}
                for m in extra:
                    if m["condition"] not in conditions and owners.setdefault(m["event"], name) == name:
                        available[name].append(m)
                        conditions.add(m["condition"])
                        extra_conditions.add(m["condition"])
            break
        self.discovery_errors = errors

        def priority(market):
            return (
                not any(price_band(p) for p in market["indicative"]),
                self.last_event_scan.get(market["event"], 0),
                self.last_market_scan.get(market["condition"], 0),
                market["condition"] not in extra_conditions,
            )

        selected = []
        for candidates in available.values():
            ranked = sorted(candidates, key=priority)
            chosen = {}
            # Reserve two slots for the under-sampled 80–97 cent range and one
            # for the expensive tail. Unused slots return to the rotation.
            middle = [m for m in ranked if any(.80 <= p < .97 for p in m["indicative"])]
            high = [m for m in ranked if any(.97 <= p < 1. for p in m["indicative"])]
            for group, seats in ((middle, 2), (high, 1), (ranked, 4)):
                count = 0
                for m in group:
                    if m["event"] in chosen:
                        continue
                    chosen[m["event"]] = m
                    count += 1
                    if count == seats or len(chosen) == 4:
                        break
                if len(chosen) == 4:
                    break
            selected.extend(chosen.values())

        # Later pages disappear between visits. Keep bounded recent identifiers
        # so returning to a page also rotates its parents and eligible siblings.
        for history, key in ((self.last_event_scan, "event"), (self.last_market_scan, "condition")):
            for market in selected:
                identifier = market[key]
                history.pop(identifier, None)
                history[identifier] = now
            while len(history) > 2048:
                del history[next(iter(history))]
        return selected

    def _enqueue(self, now, turn):
        # Alternate categories and distant weeks rather than filling the
        # database with dozens of adjacent races in a single election.
        week_order = (
            0,
            8,
            16,
            2,
            10,
            18,
            4,
            12,
            20,
            6,
            14,
            22,
            1,
            9,
            17,
            3,
            11,
            19,
            5,
            13,
            21,
            7,
            15,
            23,
        )
        cat = CATEGORIES[turn % len(CATEGORIES)]
        cycle = turn // len(CATEGORIES)
        week = week_order[cycle % len(week_order)]
        end = (now // DAY - 2 - week * 7) * DAY
        offset = 64 * ((cycle // len(week_order)) % 4)
        rows = self._catalog(cat, True, end - 7 * DAY, end, offset)
        for raw in rows:
            try:
                market = schedule(raw, cat[1], now)
            except (KeyError, TypeError, ValueError):
                continue
            if not market:
                continue
            self.db.execute(
                "INSERT OR IGNORE INTO event_jobs VALUES(?,?,?,NULL,'{}',0,0,?)",
                (cat[1], market["event"], json.dumps(market), 2**62),
            )

    @staticmethod
    def _history_page(job):
        category, event, raw, cursor, best, _, _, cutoff = job
        market = json.loads(raw)
        params = {
            "condition": market["condition"],
            "taker_only": "true",
            "side": "BUY",
            "limit": 400,
        }
        if cursor:
            params["cursor"] = cursor
        page = public_json(TAPE + "/trades", params)
        best, new_cursor, done, oldest = collect_page(market, page, json.loads(best))
        if (not done and cursor == new_cursor) or (
            page["data"] and int(page["data"][0]["timestamp"]) > cutoff
        ):
            raise ValueError("历史成交流未按游标连续推进")
        return category, event, new_cursor, best, done, (0 if done else oldest)

    def refresh_history(self, now, needs=()):
        with self.history_lock:
            return self._refresh(now, needs)

    @staticmethod
    def _target_rank(job, needs):
        """Price and side are knowable only from prints at the historical observation time."""
        category, _, raw, _, best, _, _, cutoff = job
        market = json.loads(raw)
        best = json.loads(best)
        # Do not use the official payout, final prices, or prints after the anchor to rank jobs.
        rank = 0
        for target in needs:
            if target["category"] != category:
                continue
            hours = next(h for _, h, label in HORIZONS if label == target["horizon_band"])
            anchor = market["end"] - hours * HOUR
            if not market["opened"] <= anchor < market["closed"] or cutoff < anchor - HOUR:
                continue
            token = market["tokens"][market["outcomes"].index(target["side"])]
            observation = best.get(f"{token}/{hours}")
            if observation:
                # Already complete, or known to lie in a different band.
                if observation[0] > cutoff or price_band(observation[2]) != target["price_band"]:
                    continue
                rank = max(rank, 2)
            else:
                rank = max(rank, 1)
        return rank

    def _refresh(self, now, needs):
        errors = []
        catalogs_read = 0
        with self.db:
            self.db.execute(
                "DELETE FROM event_jobs WHERE json_extract(market,'$.closed') < ?",
                (now - LOOKBACK,),
            )
            row = self.db.execute(
                "SELECT value FROM event_state WHERE key='turn'"
            ).fetchone()
            turn = row[0] if row else 0
            pending = self.db.execute(
                "SELECT count(*) FROM event_jobs WHERE done=0"
            ).fetchone()[0]
            if pending < 120:
                for step in range(2):
                    try:
                        self._enqueue(now, turn + step)
                        catalogs_read += 1
                    except REMOTE_ERRORS as exc:
                        errors.append(exc)
                self.db.execute(
                    "INSERT OR REPLACE INTO event_state VALUES('turn',?)", (turn + 2,)
                )
            # One extra catalog slot rotates among categories with distinct under-sampled
            # live parent events. A persistent week cursor never depends on historical wins.
            focus = None
            if needs:
                categories = {n["category"] for n in needs}
                progress = dict(self.db.execute("SELECT key,value FROM event_state WHERE key LIKE 'focus-%'"))
                def focus_priority(pair):
                    index, name = pair
                    group = [n for n in needs if n["category"] == name]
                    gap = min(n.get("sample_gap", MIN_EVENTS) for n in group)
                    return gap, progress.get("focus-last-" + name, 0), -sum(n["events"] for n in group), index

                cat_index, focus = min(
                    ((i, name) for i, (_, name) in enumerate(CATEGORIES) if name in categories),
                    key=focus_priority,
                )
                cycle = progress.get("focus-turn-" + focus, 0)
                local_pending = self.db.execute(
                    "SELECT count(*) FROM event_jobs WHERE category=? AND done=0", (focus,)
                ).fetchone()[0]
                if local_pending < 120:
                    try:
                        # Start eight weeks back; cover each available week before deep pages.
                        self._enqueue(now, cat_index + (cycle + 1) * len(CATEGORIES))
                        catalogs_read += 1
                        self.db.execute("INSERT OR REPLACE INTO event_state VALUES(?,?)", ("focus-turn-" + focus, cycle + 1))
                    except REMOTE_ERRORS as exc:
                        errors.append(exc)
                self.db.execute("INSERT OR REPLACE INTO event_state VALUES(?,?)", ("focus-last-" + focus, now))
        # Keep eight unbiased FIFO pages. Additional pages target categories and
        # feasible anchors, preferring unfinished evidence matching side and band.
        jobs = self.db.execute(
            "SELECT * FROM event_jobs WHERE done=0 ORDER BY last_run, rowid LIMIT 8"
        ).fetchall()
        targeted = []
        if focus:
            focus_needs = [n for n in needs if n["category"] == focus]
            closest_gap = min(n.get("sample_gap", MIN_EVENTS) for n in focus_needs)
            focus_needs = [n for n in focus_needs if n.get("sample_gap", MIN_EVENTS) == closest_gap]
            available = self.db.execute(
                "SELECT * FROM event_jobs WHERE category=? AND done=0 ORDER BY last_run,rowid", (focus,)
            ).fetchall()
            shared = {(j[0], j[1]) for j in jobs}
            ranked = [(self._target_rank(j, focus_needs), j) for j in available if (j[0], j[1]) not in shared]
            targeted = [j for rank, j in sorted(ranked, key=lambda r: -r[0]) if rank][:8]
            jobs.extend(targeted)
        successes = 0
        with ThreadPoolExecutor(max_workers=3) as pool:
            for job, future in [(j, pool.submit(self._history_page, j)) for j in jobs]:
                with self.db:
                    try:
                        cat, event, cursor, best, done, cutoff = future.result()
                    except REMOTE_ERRORS as exc:
                        errors.append(exc)
                        self.db.execute(
                            "UPDATE event_jobs SET last_run=? WHERE category=? AND event=?",
                            (now, job[0], job[1]),
                        )
                        continue
                    self.db.execute(
                        "UPDATE event_jobs SET cursor=?,best=?,last_run=?,done=?,cutoff=? WHERE category=? AND event=?",
                        (cursor, json.dumps(best), now, done, cutoff, cat, event),
                    )
                    successes += 1
        self.history_errors = [str(e) for e in errors[:4]]
        if errors and not successes and (jobs or not catalogs_read):
            raise ValueError(f"历史成交流读取失败 · {errors[0]}")
        samples = []
        for raw, best, cutoff in self.db.execute(
            "SELECT market,best,cutoff FROM event_jobs WHERE best!='{}'"
        ):
            samples.extend(points(json.loads(raw), json.loads(best), cutoff))
        cohort_keys = {(n["category"], n["side"], n["price_band"], n["horizon_band"]) for n in needs}
        self.history_focus = {
            "as_of": now, "cohorts": len(needs), "category": focus, "extra_pages": len(targeted),
            "successful_pages": successes,
            "matching_events": len({s["event"] for s in samples if
                (s["category"], s["side"], s["price_band"], s["horizon_band"]) in cohort_keys}),
        }
        return samples

    @staticmethod
    def evaluate(market, token, entry_price, now, samples, *, quote_price=None):
        side = market["outcomes"][market["tokens"].index(token)]
        px = float(entry_price if quote_price is None else quote_price)
        price, horizon = price_band(px), horizon_band(market["end"] - now)
        category = market["category"]
        events = {}
        for s in samples:
            if (
                s["category"] != category
                or s["side"] != side
                or s["price_band"] != price
                or s["horizon_band"] != horizon
                or s["event"] == market["event"]
                or not s["at"] <= s["anchor"] < s["closed"] <= s["verified_at"] <= now
                or s["closed"] < now - LOOKBACK
            ):
                continue
            old = events.get(s["event"])
            if old is None or (s["condition"], s["token"]) < (
                old["condition"],
                old["token"],
            ):
                events[s["event"]] = s
        n = len(events)
        wins = sum(s["win"] is True for s in events.values())
        weeks = len({utc(s["at"]).isocalendar()[:2] for s in events.values()})
        lower = lower_bound(wins, n) if n else None
        edge = (lower - float(entry_price)) if n else None
        allowed = False
        if not price or not horizon:
            reason = "报价或剩余期限超出研究范围"
        elif n < MIN_EVENTS or weeks < MIN_WEEKS:
            reason = f"同类独立事件 {n}/{MIN_EVENTS} 个，覆盖 {weeks}/{MIN_WEEKS} 周"
        elif (
            not math.isfinite(float(entry_price))
            or not 0 < float(entry_price) < 1
            or edge <= EDGE
        ):
            reason = "胜率下限未超过含费买价 0.2 个百分点"
        else:
            allowed = True
            reason = "历史同类事件胜率下限超过含费买价 0.2 个百分点"
        required = minimum_samples(entry_price) if price and horizon else None
        if not allowed and price and horizon:
            if required is None and 0 < float(entry_price) < 1:
                reason = "含费买价加 0.2 个百分点已达到 100%，即使全部胜出也无法超过门槛"
            elif required is not None and required > n:
                if required > FOCUS_SAMPLE_LIMIT:
                    reason += f"。按此含费价即使历史全胜也需超过 {FOCUS_SAMPLE_LIMIT:,} 个独立事件"
                else:
                    reason += f"。按此含费价即使历史全胜也需 {required} 个独立事件，现有 {n}，至少还差 {required-n} 个"
        display_count = required if required is not None and required <= FOCUS_SAMPLE_LIMIT else None
        return {
            "allowed": allowed,
            "reason": reason,
            "all_win_min_samples": display_count,
            "all_win_sample_gap": max(0, display_count - n) if display_count is not None else None,
            "n": n,
            "wins": wins,
            "weeks": weeks,
            "category": category,
            "p_estimate": wins / n if n else None,
            "p_lower": lower,
            "edge": edge,
            "price_band": price,
            "horizon_band": horizon,
        }

    def book(self, market, token):
        if token not in market["tokens"]:
            raise ValueError("代币与事件不符")
        cond = market["condition"]
        with self.fee_lock:
            cached = self.fee_cache.get(cond)
        if cached is None or time.monotonic() >= cached[0]:
            rate = fees(public_json(f"{CLOB}/clob-markets/{cond}"), market, market)
            with self.fee_lock:
                self.fee_cache = {
                    k: v for k, v in self.fee_cache.items() if v[0] > time.monotonic()
                }
                self.fee_cache[cond] = (time.monotonic() + 60, rate)
        else:
            rate = cached[1]
        requested = time.time_ns() // 1_000_000
        raw = public_json(CLOB + "/book", {"token_id": token})
        received = time.time_ns() // 1_000_000
        parsed = parse_book(raw, {"token": token, "condition": cond}, received)
        levels = {
            k: [(p / SCALE, q / SCALE) for p, q in parsed[k]] for k in ("bids", "asks")
        }
        return dict(
            **levels,
            min_size=parsed["minimum"] / SCALE,
            tick=parsed["tick"] / SCALE,
            fee_rate=rate[0],
            fee_exponent=rate[1],
            source_ms=parsed["source_ms"],
            received_ms=received,
            requested_ms=requested,
        )

    def resolution(self, market):
        raw = public_json(GAMMA + "/markets/slug/" + quote(market["slug"], safe=""))
        return final_payouts(raw, market)
