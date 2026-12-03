import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pandas as pd

from core.tail_shadow_v5 import MODEL_SPECS, feature_spec_hash, record_tail_shadow


class TailShadowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'shadow.db'
        self.at = datetime(2026, 12, 3, 14, 50, 2)
        self.frame = pd.DataFrame([
            {'code': '000001', 'name': '甲公司', 'price': 10, 'high': 10.1, 'low': 9.5, 'pct_chg': 2,
             'amount': 100000, 'quote_received_at': '2026-12-03T14:50:01',
             'ask1_price': 10.01, 'bid1_price': 9.99},
            {'code': '000002', 'name': '乙公司', 'price': 9.6, 'high': 10.2, 'low': 9.5, 'pct_chg': -2,
             'amount': 120000, 'quote_received_at': '2026-12-03T14:50:01',
             'ask1_price': 9.61, 'bid1_price': 9.59},
        ])

    def test_records_both_predeclared_directions_before_labels(self):
        result = record_tail_shadow(self.path, self.frame, self.at,
                                    scheduler_run_id='run-1', snapshot_received_at=self.at)
        self.assertEqual(result['score_rows'], 4)
        self.assertEqual(result['feature_spec_hash'], feature_spec_hash())
        with closing(sqlite3.connect(self.path)) as conn:
            trend = conn.execute('''SELECT code FROM tail_shadow_scores_v5
                WHERE model_id='tail_trend_equal_v2' ORDER BY rank''').fetchall()
            reversal = conn.execute('''SELECT code FROM tail_shadow_scores_v5
                WHERE model_id='tail_reversal_equal_v2' ORDER BY rank''').fetchall()
            columns = {row[1] for row in conn.execute('PRAGMA table_info(tail_shadow_scores_v5)')}
            stored_hash, stored_spec = conn.execute(
                'SELECT feature_spec_hash,feature_spec_json FROM tail_shadow_runs_v5').fetchone()
        self.assertEqual(trend[0][0], '000001')
        self.assertEqual(reversal[0][0], '000002')
        self.assertNotIn('net_return', columns)
        self.assertEqual(set(MODEL_SPECS), {'tail_trend_equal_v2', 'tail_reversal_equal_v2'})
        self.assertEqual(stored_hash, feature_spec_hash())
        self.assertIn('close_position', stored_spec)
        self.assertIn('minimum_independent_oos_days', stored_spec)

    def test_v2_excludes_risk_warning_and_near_limit_securities(self):
        extra = pd.DataFrame([
            {'code': '600001', 'name': '*ST风险', 'price': 5, 'high': 5.1, 'low': 4.8,
             'pct_chg': 3, 'amount': 100000, 'quote_received_at': '2026-12-03T14:50:01',
             'ask1_price': 5.01, 'bid1_price': 4.99},
            {'code': '600002', 'name': '近涨停', 'price': 10.99, 'high': 11, 'low': 10,
             'pct_chg': 9.9, 'amount': 100000, 'quote_received_at': '2026-12-03T14:50:01',
             'ask1_price': 11, 'bid1_price': 10.98},
            {'code': '300001', 'name': '近跌停', 'price': 8.1, 'high': 10, 'low': 8,
             'pct_chg': -19.1, 'amount': 100000, 'quote_received_at': '2026-12-03T14:50:01',
             'ask1_price': 8.11, 'bid1_price': 8.09},
        ])
        frame = pd.concat([self.frame, extra], ignore_index=True)
        result = record_tail_shadow(self.path, frame, self.at,
                                    scheduler_run_id='run-v2', snapshot_received_at=self.at)
        self.assertEqual(result['scored_codes'], 2)
        with closing(sqlite3.connect(self.path)) as conn:
            codes = {row[0] for row in conn.execute(
                'SELECT DISTINCT code FROM tail_shadow_scores_v5')}
            spec = conn.execute('SELECT feature_spec_json FROM tail_shadow_runs_v5').fetchone()[0]
        self.assertEqual(codes, {'000001', '000002'})
        self.assertIn('listing age is unavailable', spec)

    def test_future_or_duplicate_run_cannot_rewrite_primary_scores(self):
        record_tail_shadow(self.path, self.frame, self.at,
                           scheduler_run_id='run-1', snapshot_received_at=self.at)
        with self.assertRaises(sqlite3.IntegrityError):
            record_tail_shadow(self.path, self.frame, self.at,
                               scheduler_run_id='run-1', snapshot_received_at=self.at)
        future = self.frame.copy()
        future.loc[0, 'quote_received_at'] = '2026-12-03T14:50:03'
        with self.assertRaisesRegex(ValueError, '可用时间'):
            record_tail_shadow(self.path.with_name('future.db'), future, self.at,
                               scheduler_run_id='run-2', snapshot_received_at=self.at)


if __name__ == '__main__':
    unittest.main()
