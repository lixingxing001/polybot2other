"""优化版概率校准候选专用。一个市场只有一次预测，官方结果只影响未来市场。"""
from __future__ import annotations

import hashlib
import math

from .managed_live_book import market_book_key


# 训练和验证按市场预先分开，不随成败、重启或样本缺失改变归属。
MIN_TRAIN = 60
TRAIN_WINDOW = 600
PRIOR_WEIGHT = 20
MIN_VALIDATION = 30  # 只控制页面何时展示比较结论，不以验证集的表现调整仓位或筛选交易。
CHECKPOINTS = (10, 30, 60)
QUOTE_GRACE = 5  # 秒。只收目标时刻起五秒内第一次新报价，不用更晚的价格补空档。


def is_validation(round_id):
    return int.from_bytes(hashlib.sha256(round_id.encode()).digest()[:8], "big") % 3 == 0


def calibrated_probability(score, training, count, wins):
    """按候选方向的原始概率每 10 个百分点分组，20 个等效样本向原分数收缩。"""
    if training < MIN_TRAIN or not count:
        return None
    return (wins + PRIOR_WEIGHT * score) / (count + PRIOR_WEIGHT)


# settled_at 是本账本实际采信官方结果的时间，不能用合约到期时间替代。
OFFICIAL_JOIN = """
    FROM calibration_observations o JOIN market_rounds m USING(round_id)
    WHERE m.settlement_source='polymarket_official' AND m.outcome IN ('Up','Down')
      AND m.settled_at>=m.ends_at AND m.settled_at<=? AND o.observed_at<m.ends_at
"""


class CalibrationStudy:
    def __init__(self, store):
        self.store = store
        with store._lock, store.conn:
            store.conn.executescript("""
                CREATE UNIQUE INDEX IF NOT EXISTS calibration_one_buy
                    ON paper_orders(round_id) WHERE order_type='FAK';
                CREATE TABLE IF NOT EXISTS calibration_observations (
                    round_id TEXT PRIMARY KEY REFERENCES market_rounds(round_id),
                    observed_at REAL NOT NULL, validation INTEGER NOT NULL, side TEXT NOT NULL,
                    target REAL NOT NULL, score REAL NOT NULL, band INTEGER NOT NULL,
                    bid REAL NOT NULL, ask REAL NOT NULL, midpoint REAL NOT NULL,
                    quoted_at_ms REAL NOT NULL, received_ms REAL NOT NULL,
                    limit_price REAL NOT NULL, fee_per_share REAL NOT NULL,
                    training INTEGER NOT NULL, band_count INTEGER NOT NULL, band_wins INTEGER NOT NULL,
                    probability REAL);
                CREATE TABLE IF NOT EXISTS calibration_marks (
                    round_id TEXT REFERENCES calibration_observations(round_id),
                    seconds INTEGER NOT NULL, matched_at REAL NOT NULL, observed_at REAL NOT NULL,
                    source_ms REAL NOT NULL, received_ms REAL NOT NULL, bid REAL NOT NULL, ask REAL NOT NULL,
                    fill_price REAL NOT NULL, cost_per_share REAL NOT NULL,
                    PRIMARY KEY(round_id, seconds));
            """)

    def first_signal(self, frame, signal, limit, fee):
        """只在第一次满足主账户优化版条件时冻结预测，未下单的市场也参与评分。"""
        market, at = frame.market, frame.observed_at
        slug, side, score = market.round_id, signal.side, signal.confidence
        book = frame.quotes[side]
        if (frame.quote_error(side, at) or not market.started_at <= at < market.ends_at
                or not (0.5 <= score <= 1 and 0 < book["best_ask"] <= limit < 1 and math.isfinite(fee) and fee >= 0)):
            raise ValueError("候选概率或含费报价无效")
        with self.store._lock:
            original = self.store.get_round(slug)
            if (not original or original["outcome"] or
                    market_book_key(market) != tuple(original[k] for k in ("round_id", "condition_id", "up_token", "down_token"))):
                raise ValueError("本局缺少一致的市场身份或已经结算")
            conn = self.store.conn
            row = conn.execute("SELECT * FROM calibration_observations WHERE round_id=?", (slug,)).fetchone()
            if row:
                return dict(row)
            band = min(9, int(score * 10))
            # 最多使用最近 600 个训练市场。迟到的官方结果不能改写已记录的校准概率。
            n, count, wins = conn.execute("""
                SELECT count(*), count(*) FILTER (WHERE band=?),
                       count(*) FILTER (WHERE band=? AND correct) FROM (
                    SELECT o.band, m.outcome=o.side AS correct """ + OFFICIAL_JOIN + """
                    AND o.validation=0 AND m.ends_at<=? ORDER BY m.ends_at DESC LIMIT ?)""",
                (band, band, at, market.started_at, TRAIN_WINDOW)).fetchone()
            prob = calibrated_probability(score, n, count, wins)
            bid, ask = book["best_bid"], book["best_ask"]
            with conn:
                conn.execute("""INSERT INTO calibration_observations
                    (round_id,observed_at,validation,side,target,score,band,bid,ask,midpoint,
                     quoted_at_ms,received_ms,limit_price,fee_per_share,training,band_count,band_wins,probability)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (slug, at, is_validation(slug), side, market.target_price, score, band, bid, ask, (bid+ask)/2,
                     book["source_ms"], book["received_ms"], limit, fee, n, count, wins, prob))
            return dict(conn.execute("SELECT * FROM calibration_observations WHERE round_id=?", (slug,)).fetchone())

    def mark(self, frame, matched_at, side, price, unit_cost):
        """从实际撮合时间起算。目标时刻前缓存的盘口、过期盘口和跨局报价不参与。"""
        at = frame.observed_at
        if frame.quote_error(side, at) or at >= frame.market.ends_at:
            return
        book = frame.quotes[side]
        for seconds in CHECKPOINTS:
            due = matched_at + seconds
            if not due <= at <= due + QUOTE_GRACE:
                continue
            if min(book["source_ms"], book["received_ms"]) < due * 1000:
                continue
            with self.store._lock, self.store.conn:
                self.store.conn.execute("""INSERT OR IGNORE INTO calibration_marks
                    (round_id,seconds,matched_at,observed_at,source_ms,received_ms,bid,ask,fill_price,cost_per_share)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (frame.market.round_id, seconds, matched_at, at, book["source_ms"], book["received_ms"],
                     book["best_bid"], book["best_ask"], price, unit_cost))

    def snapshot(self, now):
        conn = self.store.conn
        with self.store._lock:
            latest = conn.execute("""SELECT * FROM calibration_observations ORDER BY rowid DESC LIMIT 1""").fetchone()
            # 三种评分使用完全相同的验证市场和方向，排除模型尚未完成训练的预热记录。
            stats = dict(conn.execute("""
                SELECT count(*) AS settled, count(*) FILTER (WHERE validation=0) AS training,
                       count(estimate) AS validation, avg(estimate) AS mean_probability,
                       avg(CASE WHEN estimate IS NOT NULL THEN correct END) AS hit_rate,
                       avg((estimate-correct)*(estimate-correct)) AS brier,
                       avg((base-correct)*(base-correct)) AS base_brier,
                       avg((quote-correct)*(quote-correct)) AS market_brier
                FROM (SELECT o.validation, m.outcome=o.side AS correct,
                    CASE WHEN o.validation=1 THEN o.probability END AS estimate,
                    CASE WHEN o.validation=1 AND o.probability IS NOT NULL THEN o.score END AS base,
                    CASE WHEN o.validation=1 AND o.probability IS NOT NULL THEN o.midpoint END AS quote
                    """ + OFFICIAL_JOIN + ")", (now,)).fetchone())
            stats["observed"] = conn.execute("SELECT count(*) FROM calibration_observations").fetchone()[0]
            stats["validation_fills"], stats["validation_net"] = conn.execute("""
                SELECT count(*),sum(t.pnl) FROM trades t JOIN calibration_observations o USING(round_id)
                WHERE o.validation=1 AND t.status='SETTLED' AND t.settlement_source='polymarket_official'
                AND t.settled_at<=?""", (now,)).fetchone()
            # 单位为每份美元。CLV 用同方向中间价减实际成交均价，另列扣除买入费用后的价差。
            marks = {r["seconds"]: dict(r) for r in conn.execute("""
                SELECT seconds, count(*) AS samples, avg((bid+ask)/2-fill_price) AS clv,
                    avg((bid+ask)/2-cost_per_share) AS after_buy_fee
                FROM calibration_marks GROUP BY seconds""")}
        stats.update(min_training=MIN_TRAIN, min_validation=MIN_VALIDATION, latest=dict(latest) if latest else None,
                     marks=[marks.get(s, dict(seconds=s, samples=0, clv=None, after_buy_fee=None)) for s in CHECKPOINTS])
        return stats
