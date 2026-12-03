import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from core.scheduler_receipts_v5 import write_receipt
from scripts.audit_v5_production_acceptance import audit_production_acceptance
from scripts.collect_intraday_quotes import store_snapshot


class ProductionAcceptanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.receipts = self.root / 'receipts'
        self.snapshots = self.root / 'snapshots.db'
        self.briefing = self.root / 'brief.md'
        self.briefing.write_text('reference', encoding='utf-8')
        self.digest = hashlib.sha256(self.briefing.read_bytes()).hexdigest()

    def _day(self, day='2026-12-02', run_id='30000000-0000-0000-0000-000000000001'):
        write_receipt(self.receipts, {'version': 1, 'run_id': run_id,
            'scheduled_date': day, 'phase': 'finished', 'outcome': 'briefing_ready',
            'started_at_beijing': day + 'T14:50:00',
            'finished_at_beijing': day + 'T14:50:05', 'exit_code': 0,
            'briefing_path': str(self.briefing), 'briefing_sha256': self.digest,
            'host_status': 'reference'})
        frame = pd.DataFrame([{'code': '000001',
            'quote_time': day.replace('-', '') + '145002',
            'quote_received_at': day + 'T14:50:03', 'price': 10,
            'volume': 1, 'amount': 1000, 'bid1_price': 9.99,
            'bid1_qty_raw': 1, 'ask1_price': 10.01, 'ask1_qty_raw': 1}])
        frame.attrs['expected_codes'] = 1
        universe = {'codes': ['000001'], 'snapshot_id': 'universe-' + day,
                    'observed_at': datetime.fromisoformat(day + 'T14:30:00'),
                    'source': 'test-universe'}
        store_snapshot(self.snapshots, frame, datetime.fromisoformat(day + 'T14:50:04'),
                       universe_snapshot=universe, scheduler_run_id=run_id, decision_eligible=True,
                       require_row_receipts=True)

    def _evidence(self):
        path = self.root / 'model.json'
        path.write_text(json.dumps({'version': 1, 'ledger_comparison_passed': True,
            'execution_verified': True, 'point_in_time_verified': True,
            'annual_review_passed': True, 'regime_review_passed': True,
            'multiple_testing_reviewed': True, 'manual_release_approved': True,
            'oos_trading_days': 60, 'net_expectancy': 0.001,
            'relative_ci_low': 0.0001}), encoding='utf-8')
        return path

    def test_reference_ready_is_separate_from_missing_model_evidence(self):
        self._day()
        report = audit_production_acceptance(
            self.receipts, self.snapshots, date(2026, 12, 2), date(2026, 12, 2),
            minimum_trading_days=1, trading_day_fn=lambda _: True,
            model_gate_reasons=['gate'])
        self.assertTrue(report['reference_service_ready'])
        self.assertTrue(report['formal_data_ready'])
        self.assertFalse(report['production_ready'])

    def test_complete_evidence_and_open_gate_pass(self):
        self._day()
        report = audit_production_acceptance(
            self.receipts, self.snapshots, date(2026, 12, 2), date(2026, 12, 2),
            minimum_trading_days=1, trading_day_fn=lambda _: True,
            model_evidence_path=self._evidence(), model_gate_reasons=[],
            shadow_db=self.root / 'missing-shadow.db')
        self.assertTrue(report['production_ready'])
        self.assertEqual(report['shadow_maturity']['status'], 'unavailable')
        self.assertFalse(report['shadow_maturity']['execution_verified'])
        self.assertFalse(report['shadow_maturity']['costs_applied'])
        self.assertEqual(report['shadow_maturity']['start'], '2026-12-02')
        self.assertEqual(report['shadow_maturity']['end'], '2026-12-02')

    def test_duplicate_success_cannot_open_production_gate(self):
        self._day()
        write_receipt(self.receipts, {'version': 1,
            'run_id': '20000000-0000-0000-0000-000000000001',
            'scheduled_date': '2026-12-02', 'phase': 'finished',
            'outcome': 'briefing_ready', 'started_at_beijing': '2026-12-02T14:51:00',
            'finished_at_beijing': '2026-12-02T14:51:05', 'exit_code': 0,
            'briefing_path': str(self.briefing), 'briefing_sha256': self.digest,
            'host_status': 'reference'})
        report = audit_production_acceptance(
            self.receipts, self.snapshots, date(2026, 12, 2), date(2026, 12, 2),
            minimum_trading_days=1, trading_day_fn=lambda _: True,
            model_evidence_path=self._evidence(), model_gate_reasons=[])
        self.assertEqual(report['scheduler']['duplicate_success_days'], ['2026-12-02'])
        self.assertFalse(report['reference_service_ready'])
        self.assertFalse(report['formal_data_ready'])
        self.assertFalse(report['production_ready'])

    def test_ineligible_or_stale_snapshot_blocks_formal_data(self):
        self._day()
        with closing(sqlite3.connect(self.snapshots)) as conn, conn:
            conn.execute('UPDATE intraday_snapshots_v5 SET decision_eligible=0')
        report = audit_production_acceptance(
            self.receipts, self.snapshots, date(2026, 12, 2), date(2026, 12, 2),
            minimum_trading_days=1, trading_day_fn=lambda _: True,
            model_evidence_path=self._evidence(), model_gate_reasons=[])
        self.assertFalse(report['formal_data_ready'])
        self.assertFalse(report['production_ready'])

    def test_missing_snapshot_database_fails_closed(self):
        self._day()
        self.snapshots.unlink()
        report = audit_production_acceptance(
            self.receipts, self.snapshots, date(2026, 12, 2), date(2026, 12, 2),
            minimum_trading_days=1, trading_day_fn=lambda _: True,
            model_evidence_path=self._evidence(), model_gate_reasons=[])
        self.assertFalse(report['formal_data_ready'])


if __name__ == '__main__':
    unittest.main()
