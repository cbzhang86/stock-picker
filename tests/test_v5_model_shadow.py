import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from core.model_challengers_v5 import challenger_artifact_hash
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


def _artifact(activation='2026-12-04T14:50:00'):
    artifact = {
        'version': 1,
        'model_id': 'elastic_net_return_proxy_v1',
        'model_family': 'ElasticNet',
        'training_data_convention': 'daily_close_proxy',
        'release_eligible': False,
        'features': ['hot_theme', 'liq_dev'],
        'train_end_exclusive': '2026-06-30T00:00:00',
        'train_rows': 100,
        'train_days': 20,
        'imputer_median': [50.0, 50.0],
        'scaler_mean': [50.0, 50.0],
        'scaler_scale': [10.0, 10.0],
        'coefficients': [0.01, -0.01],
        'intercept': 0.0,
        'alpha': 0.001,
        'l1_ratio': 0.5,
        'warning': 'shadow only',
        'metadata': {'forward_activation_not_before': activation},
    }
    artifact['artifact_hash'] = challenger_artifact_hash(artifact)
    return artifact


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

    def test_frozen_challenger_round_trip_and_tamper_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'shadow.db'
            result = record_model_shadow(
                path, _rows(), '2026-12-04T14:50:02', scheduler_run_id='run-1',
                challenger_artifact=_artifact())
            self.assertEqual(result['challenger_models'],
                             ['elastic_net_return_proxy_v1'])
            self.assertEqual(audit_model_shadow(path, 'run-1')['status'], 'verified')
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("UPDATE model_shadow_features_v5 "
                             "SET challenger_scores_json='{}' WHERE code='000001'")
            self.assertEqual(audit_model_shadow(path, 'run-1')['status'], 'invalid')

    def test_challenger_before_activation_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, '早于'):
                record_model_shadow(
                    Path(tmp) / 'shadow.db', _rows(), '2026-12-04T14:50:02',
                    scheduler_run_id='run-1',
                    challenger_artifact=_artifact('2026-12-07T14:50:00'))

    def test_legacy_shadow_schema_is_migrated_without_losing_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'shadow.db'
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('''CREATE TABLE model_shadow_runs_v5 (
                    scheduler_run_id TEXT PRIMARY KEY, signal_time TEXT NOT NULL,
                    created_at TEXT NOT NULL, feature_spec_hash TEXT NOT NULL,
                    feature_spec_json TEXT NOT NULL, g_spec_hash TEXT NOT NULL,
                    feature_rows INTEGER NOT NULL)''')
                conn.execute('''CREATE TABLE model_shadow_features_v5 (
                    scheduler_run_id TEXT NOT NULL, code TEXT NOT NULL,
                    production_rank INTEGER NOT NULL, production_score REAL NOT NULL,
                    features_json TEXT NOT NULL, g_scores_json TEXT NOT NULL,
                    feature_available_at TEXT NOT NULL,
                    PRIMARY KEY(scheduler_run_id,code))''')
                conn.execute("INSERT INTO model_shadow_runs_v5 VALUES "
                             "('legacy','2026-12-03T14:50:00','x','x','{}','x',1)")
                conn.execute("INSERT INTO model_shadow_features_v5 VALUES "
                             "('legacy','000001',1,1.0,'{}','{}',"
                             "'2026-12-03T14:50:00')")
            record_model_shadow(path, _rows(), '2026-12-04T14:50:02',
                                scheduler_run_id='run-1')
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute(
                    'SELECT COUNT(*) FROM model_shadow_runs_v5').fetchone()[0], 2)
                self.assertEqual(conn.execute(
                    'SELECT challenger_scores_json FROM model_shadow_features_v5 '
                    "WHERE scheduler_run_id='legacy'").fetchone()[0], '{}')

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
