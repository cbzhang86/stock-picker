import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from feedback.tracker import PredictionTracker


class ProxyStatisticsTests(unittest.TestCase):
    def test_horizon_sample_counts_and_strict_profit_definition(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / 'predictions.db')
            tracker = PredictionTracker(path)
            first = tracker.log_prediction('2026-11-10', '000001', 'a', 'short', 1, '', 10)
            second = tracker.log_prediction('2026-11-10', '000002', 'b', 'short', 1, '', 10)
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.executemany('INSERT INTO outcomes (prediction_id,t1_return,t5_return) VALUES (?,?,?)',
                                 [(first, 0, None), (second, 2, -1)])
            result = tracker.calc_accuracy(mode='short')
            self.assertEqual(result['total_t1'], 2)
            self.assertEqual(result['total_t5'], 1)
            self.assertEqual(result['win_rate_t1'], 50)
            self.assertEqual(result['win_rate_t5'], 0)
