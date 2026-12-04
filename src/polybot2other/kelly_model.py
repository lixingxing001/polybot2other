"""Independent, prospective probability evidence for fractional-Kelly Paper.

The fixed bins and evidence thresholds are research policy, not a statistical
guarantee. Raw strategy scores never substitute for an unavailable calibrated
estimate. Every market contributes at most one candidate and one official label.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import math
from numbers import Real
from pathlib import Path
import sqlite3
import stat
import statistics
import threading
import time


LEGACY_VERSION = "kelly-probability-v1-20261126"
POLICY_VERSION = "kelly-price-residual-v2-20261130"
POLICY = {
    "version": POLICY_VERSION,
    "window_seconds": 30 * 86400,
    "score_bin_width": .1,
    "remaining_boundary_seconds": 120,
    "min_training_markets": 60,
    "min_training_blocks": 12,
    "min_training_span_seconds": 86400,
    "block_seconds": 1800,
    "wilson_z": 1.6448536269514722,
    "block_error_multiple": 1.645,
    "min_validation_markets": 30,
    "min_validation_blocks": 8,
    "max_calibration_gap": .08,
}
IDENTITY = "KELLY_INDEPENDENT_PROBABILITY_PAPER_V1"
OFFICIAL_SOURCE = "Gamma:outcomePrices"


def _number(value, name, minimum=None, maximum=None, *, exclusive_min=False):
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{name} must be a finite number")
    try:
        value = float(value)
    except (ValueError, OverflowError, TypeError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if (not math.isfinite(value) or (minimum is not None and
            (value <= minimum if exclusive_min else value < minimum))
            or (maximum is not None and value > maximum)):
        raise ValueError(f"{name} is outside its supported range")
    return value


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)


def kelly_fraction(p, c, fraction=.25, max_fraction=.005):
    """Fraction of strategy capital spent, for a binary hold-to-settlement bet."""
    p = _number(p, "p", 0, 1)
    c = _number(c, "c", 0, 1, exclusive_min=True)
    if c >= 1:
        raise ValueError("c must be less than one")
    fraction = _number(fraction, "fraction", 0, 1, exclusive_min=True)
    maximum = _number(max_fraction, "max_fraction", 0, 1)
    return min(maximum, fraction * max(0., (p-c)/(1-c)))


def _candidate(side, raw_score, time_left, signal_family):
    if side not in ("Up", "Down"):
        raise ValueError("side must be Up or Down")
    if (not isinstance(signal_family, str) or not signal_family
            or len(signal_family) > 80 or not all(c.isalnum() or c == "_" for c in signal_family)):
        raise ValueError("signal_family must be an explicit model identifier")
    score = _number(raw_score, "raw_score", 0, 1)
    left = _number(time_left, "time_left", 0, 300, exclusive_min=True)
    index = min(9, int(math.floor(score*10 + 1e-12)))
    stage = "remaining_le_120" if left <= 120 else "remaining_gt_120"
    return score, left, f"{signal_family}:{side}:score_{index}:{stage}"


def _round(value):
    if not isinstance(value, str) or not value or len(value) > 240:
        raise ValueError("round_id must be a nonempty market identifier")
    return value


def _wilson_lower(wins, count):
    z = POLICY["wilson_z"]
    rate = wins/count
    return ((rate + z*z/(2*count)) - z*math.sqrt(rate*(1-rate)/count + z*z/(4*count*count))) / (1+z*z/count)


def price_probability(quote, mean_quote, historical_rate):
    """Shift the cohort's realized payout by the current quote's difference from its mean."""
    return max(0., min(1., historical_rate + (quote - mean_quote)))


def _validation(records):
    """Each row holds the saved forecast, raw score, outcome, block, quote and incumbent."""
    n = len(records)
    blocks = len({r[3] for r in records})
    ready = n >= POLICY["min_validation_markets"] and blocks >= POLICY["min_validation_blocks"]
    def brier(index):
        return statistics.mean((r[index]-r[2])**2 for r in records) if n else None
    loss, raw, quotes, incumbent = (brier(i) for i in (0, 1, 4, 5))
    mean = statistics.mean(r[0] for r in records) if n else None
    rate = statistics.mean(r[2] for r in records) if n else None
    gap = abs(mean-rate) if n else None
    return {"markets":n, "blocks":blocks, "sufficient":ready, "brier_est":loss, "brier_raw":raw,
            "brier_quote":quotes, "brier_incumbent":incumbent, "mean_probability":mean, "win_rate":rate,
            "calibration_gap":gap, "passed":bool(ready and loss <= min(raw,quotes,incumbent)+1e-12
                                                 and gap <= POLICY["max_calibration_gap"]+1e-12)}


class KellyModel:
    def __init__(self, path, clock=time.time):
        self.path = Path(path).absolute()
        self.clock = clock
        self.lock = threading.RLock()
        self._last_prediction = None
        self.conn = None
        if not callable(clock):
            raise ValueError("clock must be callable")
        # Do not follow any symlink into an existing account directory.
        if any(p.is_symlink() for p in (self.path, *self.path.parents)):
            raise ValueError("Kelly probability database must not use symlinks")
        if self.path.exists():
            info = self.path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Kelly probability database must be a private regular file")
            with sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True) as db:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "kelly_probability_identity" not in tables:
                    raise ValueError("Refusing to open a foreign probability database")
                row = db.execute("SELECT identity,policy_json FROM kelly_probability_identity WHERE id=1").fetchone()
                valid = (_json(POLICY), _json({**POLICY, "version": LEGACY_VERSION}))
                if row is None or row[0] != IDENTITY or row[1] not in valid:
                    raise ValueError("Kelly probability identity or frozen policy differs")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.conn = sqlite3.connect(self.path, check_same_thread=False, timeout=5)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL")
            with self.lock, self.conn:
                self.conn.executescript("""
                    CREATE TABLE IF NOT EXISTS kelly_probability_identity(
                        id INTEGER PRIMARY KEY CHECK(id=1),identity TEXT NOT NULL,
                        policy_json TEXT NOT NULL,created_at REAL NOT NULL);
                    CREATE TABLE IF NOT EXISTS kelly_probability_observations(
                        round_id TEXT PRIMARY KEY,signal_family TEXT NOT NULL,side TEXT NOT NULL,
                        raw_score REAL NOT NULL,time_left REAL NOT NULL,bucket TEXT NOT NULL,
                        decision_at REAL NOT NULL,ends_at REAL NOT NULL,quote_cost REAL NOT NULL,
                        snapshot_id TEXT NOT NULL,recorded_at REAL NOT NULL,
                        prediction_json TEXT NOT NULL,provenance_json TEXT NOT NULL,
                        outcome TEXT,label_observed_at REAL,label_source TEXT);
                    CREATE INDEX IF NOT EXISTS kelly_probability_bucket_labels
                        ON kelly_probability_observations(bucket,label_observed_at);
                    CREATE TABLE IF NOT EXISTS kelly_probability_versions(
                        version TEXT PRIMARY KEY,policy_json TEXT NOT NULL,started_at REAL NOT NULL);
                """)
                self.conn.execute("INSERT OR IGNORE INTO kelly_probability_identity VALUES(1,?,?,?)",
                                  (IDENTITY, _json(POLICY), self._now()))
                self.conn.execute("INSERT OR IGNORE INTO kelly_probability_versions VALUES(?,?,?)",
                                  (POLICY_VERSION, _json(POLICY), self._now()))
                registered = self.conn.execute("SELECT policy_json FROM kelly_probability_versions WHERE version=?",
                                               (POLICY_VERSION,)).fetchone()[0]
                if registered != _json(POLICY):
                    raise ValueError("Kelly estimator version differs from its registered policy")
        except Exception:
            if self.conn is not None:
                self.conn.close()
            raise

    def _now(self):
        return _number(self.clock(), "clock", 0)

    @contextmanager
    def _transaction(self):
        with self.lock:
            if self.conn.in_transaction:
                raise RuntimeError("Probability mutation requires its own transaction")
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise

    def _prediction(self, side, score, left, at, family, exclude_round, quote_cost=None):
        _, _, bucket = _candidate(side, score, left, family)
        rows = self.conn.execute("""
            SELECT * FROM kelly_probability_observations
            WHERE bucket=? AND outcome IS NOT NULL AND label_source=?
                AND label_observed_at<? AND ends_at<? AND recorded_at<=?
                AND decision_at>=? AND decision_at<? AND round_id<>?
            ORDER BY decision_at,round_id
        """, (bucket, OFFICIAL_SOURCE, at, at, at, at-POLICY["window_seconds"], at,
              exclude_round or "")).fetchall()
        block_values = {}
        wins = 0
        for row in rows:
            won = int(row["side"] == row["outcome"])
            wins += won
            block_values.setdefault(int(row["decision_at"]//POLICY["block_seconds"]), []).append((won,row["quote_cost"]))
        count, blocks = len(rows), len(block_values)
        span = rows[-1]["decision_at"]-rows[0]["decision_at"] if rows else 0.
        sufficient = (count >= POLICY["min_training_markets"] and blocks >= POLICY["min_training_blocks"]
                      and span >= POLICY["min_training_span_seconds"])
        mean_quote = statistics.mean(r["quote_cost"] for r in rows) if rows else None
        reference = mean_quote if quote_cost is None else quote_cost
        bucket_est = candidate = p_est = None
        lower = block_lower = wilson = None
        if sufficient:
            bucket_est = (wins+1)/(count+2)
            candidate = p_est = price_probability(reference, mean_quote, bucket_est)
            means = [statistics.mean(w-q for w,q in values) for values in block_values.values()]
            block_lower = p_est - POLICY["block_error_multiple"] * statistics.stdev(means)/math.sqrt(blocks)
            wilson = price_probability(reference, mean_quote, _wilson_lower(wins, count))
            lower = max(0., min(1., wilson, block_lower))
        old_checks, new_checks = [], []
        for row in rows:
            prior = json.loads(row["prediction_json"])
            version = prior.get("policy_version")
            incumbent = prior.get("p_est") if version == LEGACY_VERSION else prior.get("bucket_estimate")
            if incumbent is None:
                continue
            observed = (row["raw_score"], int(row["side"]==row["outcome"]),
                        int(row["decision_at"]//POLICY["block_seconds"]), row["quote_cost"], incumbent)
            old_checks.append((incumbent,*observed))
            if version == POLICY_VERSION and prior.get("price_estimate") is not None:
                new_checks.append((prior["price_estimate"],*observed))
        old_validation, new_validation = _validation(old_checks), _validation(new_checks)
        use_bucket = old_validation["passed"] and not new_validation["passed"]
        validation = old_validation if use_bucket else new_validation
        if sufficient and use_bucket:
            p_est = bucket_est
            wilson = _wilson_lower(wins,count)
            means = [statistics.mean(w for w,_ in values) for values in block_values.values()]
            block_lower = p_est - POLICY["block_error_multiple"] * statistics.stdev(means)/math.sqrt(blocks)
            lower = max(0.,min(wilson,block_lower))
        ready = bool(sufficient and validation["passed"])
        if not sufficient:
            reason = f"概率训练证据不足：{count}/60 个市场、{blocks}/12 个时间块、跨度 {span/3600:.1f}/24 小时"
        elif not validation["sufficient"]:
            reason = (f"新版前向验证积累中：{validation['markets']}/30 个已结预测、{validation['blocks']}/8 个时间块"
                      f"。同组原估计已积累 {old_validation['markets']} 个已结预测")
        elif not validation["passed"]:
            reason = "概率前向验证未通过：Brier 误差或校准偏差不满足冻结标准"
        else:
            reason = ("分桶胜率" if use_bucket else "报价校准胜率") + "通过验证，继续检查含费成本和账户风险"
        return {"ready": ready, "reason": reason, "policy_version": POLICY_VERSION,
                "reference_cost": reference, "training_mean_cost": mean_quote,
                "bucket_estimate": bucket_est, "price_estimate": candidate,
                "estimator": "bucket" if use_bucket else "price_residual",
                "bucket": bucket, "signal_family": family, "side": side, "raw_score": score,
                "time_left": left, "decision_at": at, "p_est": p_est, "p_conservative": lower,
                "training": {"markets": count, "wins": wins, "blocks": blocks,
                    "span_seconds": span, "latest_label_at": max((r["label_observed_at"] for r in rows), default=None),
                    "wilson_lower": wilson, "block_lower": block_lower, "sufficient": sufficient},
                "validation": validation, "bucket_validation":old_validation, "price_validation":new_validation,
                "method_limit": "冻结分桶、Wilson 与时间块折扣均为 Paper 研究假设，相关性和非平稳性仍可能使概率失真。"}

    def predict(self, side, raw_score, time_left, decision_at, exclude_round=None, *, signal_family="MAIN", quote_cost=None):
        score, left, _ = _candidate(side, raw_score, time_left, signal_family)
        at = _number(decision_at, "decision_at", 0)
        if quote_cost is not None:
            quote_cost = _number(quote_cost, "quote_cost", 0, 1)
        if at > self._now():
            raise ValueError("Cannot predict using a future decision clock")
        if exclude_round is not None:
            _round(exclude_round)
        with self.lock:
            result = self._prediction(side, score, left, at, signal_family, exclude_round, quote_cost)
            self._last_prediction = result
            return json.loads(_json(result))

    @staticmethod
    def _record(row):
        if row is None:
            return None
        value = dict(row)
        prediction = json.loads(value.pop("prediction_json"))
        value["provenance"] = json.loads(value.pop("provenance_json"))
        return {**prediction, **value, "prediction": prediction}

    def get(self, round_id):
        _round(round_id)
        with self.lock:
            return self._record(self.conn.execute("SELECT * FROM kelly_probability_observations WHERE round_id=?",
                                                 (round_id,)).fetchone())

    def observe(self, round_id, side, raw_score, time_left, decision_at, ends_at, quote_cost,
                signal_family="MAIN", snapshot_id="", provenance=None):
        _round(round_id)
        # Repeated polling (even after settlement) reads the original candidate;
        # it cannot refresh its timestamps, probability, side or quoted costs.
        with self.lock:
            existing = self.get(round_id)
            if existing is not None:
                return existing
        score, left, bucket = _candidate(side, raw_score, time_left, signal_family)
        at = _number(decision_at, "decision_at", 0)
        end = _number(ends_at, "ends_at", 0)
        cost = _number(quote_cost, "quote_cost", 0, 1, exclusive_min=True)
        now = self._now()
        if at > now or end <= now or cost >= 1:
            raise ValueError("Candidate time or per-share cost is invalid")
        if not isinstance(snapshot_id, str) or len(snapshot_id) > 512:
            raise ValueError("Invalid candidate snapshot id")
        try:
            encoded = _json({} if provenance is None else provenance)
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError("Invalid candidate provenance") from exc
        if len(encoded.encode()) > 32768:
            raise ValueError("Candidate provenance is too large")
        with self._transaction():
            existing = self.get(round_id)
            if existing is not None:
                return existing
            created = self.conn.execute("SELECT created_at FROM kelly_probability_identity WHERE id=1").fetchone()[0]
            if at < created:
                raise ValueError("Historical candidates cannot masquerade as this run's forward observations")
            prediction = self._prediction(side, score, left, at, signal_family, round_id, cost)
            self.conn.execute("""INSERT INTO kelly_probability_observations(
                round_id,signal_family,side,raw_score,time_left,bucket,decision_at,ends_at,
                quote_cost,snapshot_id,recorded_at,prediction_json,provenance_json)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (round_id, signal_family, side, score, left, bucket, at, end, cost, snapshot_id,
                 now, _json(prediction), encoded))
            self._last_prediction = prediction
            return self.get(round_id)

    def resolve(self, round_id, outcome, observed_at, source=OFFICIAL_SOURCE):
        _round(round_id)
        if source != OFFICIAL_SOURCE or outcome not in ("Up", "Down"):
            raise ValueError("Only explicit official Up/Down labels are accepted")
        at = _number(observed_at, "observed_at", 0)
        now = self._now()
        if at > now:
            raise ValueError("Official label receipt cannot come from the future")
        # The availability time is when this process actually first learned it,
        # not an old settlement timestamp supplied during historical import.
        available = max(at, now)
        with self._transaction():
            row = self.conn.execute("SELECT * FROM kelly_probability_observations WHERE round_id=?", (round_id,)).fetchone()
            if row is None:
                raise ValueError("Cannot label an unknown candidate")
            if at < row["ends_at"] or available < row["recorded_at"]:
                raise ValueError("Official label must be observed after market end")
            if row["outcome"] is not None:
                if row["outcome"] != outcome or row["label_source"] != source:
                    raise ValueError("Conflicting official outcome")
                return self._record(row)
            self.conn.execute("UPDATE kelly_probability_observations SET outcome=?,label_observed_at=?,label_source=? WHERE round_id=?",
                              (outcome, available, source, round_id))
            return self.get(round_id)

    def pending_rounds(self, now=None):
        at = self._now() if now is None else _number(now, "now", 0)
        with self.lock:
            return [r[0] for r in self.conn.execute("SELECT round_id FROM kelly_probability_observations WHERE outcome IS NULL AND ends_at<=? ORDER BY ends_at,round_id", (at,))]

    def snapshot(self):
        now = self._now()
        with self.lock:
            total, settled = self.conn.execute("SELECT COUNT(*),COUNT(outcome) FROM kelly_probability_observations").fetchone()
            buckets = []
            for row in self.conn.execute("SELECT bucket,COUNT(*) AS observations,COUNT(outcome) AS settled FROM kelly_probability_observations GROUP BY bucket ORDER BY bucket").fetchall():
                last = self.conn.execute("SELECT * FROM kelly_probability_observations WHERE bucket=? ORDER BY decision_at DESC,round_id DESC LIMIT 1", (row["bucket"],)).fetchone()
                current = self._prediction(last["side"], last["raw_score"], last["time_left"], now, last["signal_family"], None, last["quote_cost"])
                buckets.append({**dict(row), "ready": current["ready"], "reason": current["reason"],
                                "p_est": current["p_est"], "p_conservative": current["p_conservative"],
                                "training": current["training"], "validation": current["validation"]})
            last_row = self.conn.execute("SELECT * FROM kelly_probability_observations ORDER BY recorded_at DESC,round_id DESC LIMIT 1").fetchone()
            last_prediction = self._last_prediction or (json.loads(last_row["prediction_json"]) if last_row else None)
            if last_prediction and last_prediction.get("policy_version") != POLICY_VERSION:
                last_prediction = None
            return json.loads(_json({"policy_version": POLICY_VERSION, "policy": POLICY,
                "observations": total, "settled": settled, "pending": total-settled,
                "buckets": buckets, "last_prediction": last_prediction,
                "ready": any(r["ready"] for r in buckets),
                "readiness_scope": "ready表示至少一个分桶通过；每次候选仍须检查自己的分桶",
                "validation_markets": sum(r["validation"]["markets"] for r in buckets),
                "mode": "PAPER_ONLY"}))

    def close(self):
        with self.lock:
            if self.conn is not None:
                self.conn.close()
                self.conn = None
