"""资金曲线按历史记录的序号抽样，时间窗口与返回点数均包含边界。"""
from pathlib import Path
import tempfile
import unittest

from polybot2other.storage import TradeStore


class EquityCurveWindowTests(unittest.TestCase):
    now = 1_800_000_000
    start = now - 90 * 86400

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = TradeStore(Path(tmp.name) / "paper.sqlite3", 100)
        self.addCleanup(self.store.conn.close)
        with self.store.conn:
            self.store.conn.execute("DELETE FROM equity_curve")

    def insert(self, times):
        # 主键刻意不连续。用每行不同的金额识别同一时刻的多个点。
        with self.store.conn:
            self.store.conn.executemany(
                """INSERT INTO equity_curve(id,cash_balance,open_risk,realized_pnl,total_equity,created_at)
                   VALUES(?,?,?,?,?,?)""",
                ((i * 3, 100 - i, i / 2, -i / 2, 100 - i / 2, at) for i, at in enumerate(times, 1)),
            )

    def test_empty_small_and_exact_limit_keep_every_point(self):
        curve = self.store.equity_curve_window
        self.assertEqual(curve(now=self.now), [])
        self.insert([self.start - 1, self.start, self.start + 1, self.now, self.now + 1])
        for limit in (3, 4):
            rows = curve(max_points=limit, now=self.now)
            self.assertEqual([row["created_at"] for row in rows], [self.start, self.start + 1, self.now])
        self.assertEqual(curve(days=1, max_points=2, now=self.now),
                         [dict(cash_balance=96, open_risk=2, realized_pnl=-2, total_equity=98,
                               created_at=self.now, total_pnl=-2, total_pnl_pct=-2)])

    def test_stable_sampling_with_ties_sparse_ids_and_out_of_order_timestamps(self):
        self.insert([self.now, self.start + 1, self.start, self.start + 1, self.start + 1, self.start + 2])
        self.store.conn.execute("PRAGMA query_only=ON")
        for limit, indices in [(2, [3, 1]), (3, [3, 5, 1]), (4, [3, 4, 6, 1]), (6, [3, 2, 4, 5, 6, 1])]:
            with self.subTest(limit=limit):
                for _ in range(2):
                    rows = self.store.equity_curve_window(max_points=limit, now=self.now)
                    self.assertEqual([r["cash_balance"] for r in rows], [100 - i for i in indices])
                    self.assertEqual([r["total_pnl"] for r in rows], [-i / 2 for i in indices])
        self.assertFalse(self.store.conn.in_transaction)

    def test_large_window_preserves_stride_and_never_duplicates_last_point(self):
        size = 25001
        self.insert(range(self.start, self.start + size))
        for requested in (1, 5, 101, 1002, 1200, 5000, 5001):
            with self.subTest(requested=requested):
                limit = min(5000, max(2, requested))
                step = -(-size // (limit - 1))
                expected = list(range(self.start, self.start + size - 1, step)) + [self.start + size - 1]
                rows = self.store.equity_curve_window(max_points=requested, now=self.now)
                self.assertLessEqual(len(rows), limit)
                self.assertEqual([row["created_at"] for row in rows], expected)
