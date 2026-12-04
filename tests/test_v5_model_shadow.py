import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from core.model_shadow_v5 import audit_model_shadow, record_model_shadow


def _rows():
    return [
        {'code': '000001', 'score': 72,
         'factor_scores': {'hot_theme': 80, 'liq_dev': 60, 'reversal_20d': 55,
                           'volatility': 70, 'technical': None}},
        {'code': '000002', 'score': 68,
         'factor_scores': {'hot_theme': 40, 'liq_dev': 90, 'reversal_20d': 75,
                           'volatility': 65, 'technical': 50}},
    ]


class ModelShadowTests(unittest.TestCase):
    def test_round_trip_replay_is_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'shadow.db'
            result = record_model_shadow(path, _rows(), '2026-12-04T14:50:02',
                                         scheduler_run_id='run-1')
            self.assertEqual(result['feature_rows'], 2)
            audit = audit_model_shadow(path, 'run-1')
            self.assertEqual(audit['status'], 'verified')

    def test_tampered_ablation_score_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'shadow.db'
            record_model_shadow(path, _rows(), '2026-12-04T14:50:02',
                                scheduler_run_id='run-1')
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("UPDATE model_shadow_features_v5 SET g_scores_json='{}' WHERE code='000001'")
            audit = audit_model_shadow(path, 'run-1')
            self.assertEqual(audit['status'], 'invalid')

    def test_foreign_database_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'shadow.db'
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('CREATE TABLE unrelated(value TEXT)')
            with self.assertRaisesRegex(ValueError, '独立'):
                record_model_shadow(path, _rows(), '2026-12-04T14:50:02',
                                    scheduler_run_id='run-1')

    def test_duplicate_codes_are_rejected(self):
        rows = _rows()
        rows[1]['code'] = rows[0]['code']
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, '证券'):
                record_model_shadow(Path(tmp) / 'shadow.db', rows,
                                    '2026-12-04T14:50:02', scheduler_run_id='run-1')


if __name__ == '__main__':
    unittest.main()
