import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from core.model_release_evidence_v5 import audit_model_release_evidence
from core.model_release_package_v5 import create_model_release_draft


class ModelReleasePackageTests(unittest.TestCase):
    def test_freezes_inputs_but_keeps_every_human_gate_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'research.db'
            common = {'data_source': 'fixture', 'data_hash': 'd' * 64,
                      'execution_model': 'verified-quotes', 'cost_model': 'frozen-rates',
                      'cost_schedule_v5': {'version': 1, 'commission_rate': '0.0003',
                          'minimum_commission': '5', 'transfer_rate': '0.00001',
                          'stamp_rate': '0.0005'},
                      'oos_start': '2026-01-01', 'oos_end': '2026-03-31'}
            with closing(sqlite3.connect(source)) as conn, conn:
                conn.execute('CREATE TABLE ledger_runs_v5(run_id TEXT PRIMARY KEY, metadata TEXT NOT NULL)')
                conn.executemany('INSERT INTO ledger_runs_v5 VALUES (?,?)', [
                    ('candidate', json.dumps({**common, 'strategy_version': 'tail-candidate',
                        'feature_spec_hash': 'a' * 64, 'events_sha256': 'b' * 64})),
                    ('baseline', json.dumps({**common, 'strategy_version': 'baseline',
                        'events_sha256': 'c' * 64}))])
            before = source.read_bytes()
            comparison = {'version': 1, 'candidate_id': 'candidate',
                'baseline_id': 'baseline', 'passed': True, 'reasons': [],
                'execution_verified': True, 'point_in_time_verified': True,
                'execution_evidence': {'candidate': {'issues': []}, 'baseline': {'issues': []}},
                'oos_start': '2026-01-01', 'oos_end': '2026-03-31',
                'oos_trading_days': 60, 'candidate_daily_net_expectancy': 0.001,
                'comparison': {'ci_low': 0.0001}}
            output = root / 'review-package'
            with self.assertRaisesRegex(ValueError, 'Point-in-Time'):
                create_model_release_draft(
                    source, output, candidate_id='candidate', baseline_id='baseline',
                    point_in_time_verified=False, is_trading_day=lambda _: True)
            with patch('core.model_release_package_v5.compare_ledger_runs',
                       return_value=comparison) as compare:
                draft_path = create_model_release_draft(
                    source, output, candidate_id='candidate', baseline_id='baseline',
                    point_in_time_verified=True, is_trading_day=lambda _: True)
            compare.assert_called_once()
            self.assertEqual(source.read_bytes(), before)
            draft = json.loads(draft_path.read_text(encoding='utf-8'))
            self.assertFalse(draft['manual_release_approved'])
            self.assertEqual(hashlib.sha256((output / 'ledger_snapshot_v5.db').read_bytes()).hexdigest(),
                             draft['ledger_snapshot_sha256'])
            ready, reasons, _ = audit_model_release_evidence(draft_path, minimum_oos_days=60)
            self.assertFalse(ready)
            self.assertEqual(set(reasons), {
                '分年度复核未通过', '分市场状态复核未通过',
                '多重检验未审阅', '尚未人工批准模型放行'})
            with self.assertRaises(FileExistsError):
                create_model_release_draft(
                    source, output, candidate_id='candidate', baseline_id='baseline',
                    point_in_time_verified=True, is_trading_day=lambda _: True)


if __name__ == '__main__':
    unittest.main()
