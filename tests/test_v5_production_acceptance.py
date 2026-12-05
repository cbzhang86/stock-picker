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
from core.manual_execution_ledger_v5 import initialize_manual_ledger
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
        feature_hash = 'a' * 64
        oos_start, oos_end = '2026-01-01', '2026-03-31'
        common = {'data_source': 'fixture', 'data_hash': 'd' * 64,
                  'execution_model': 'verified-quotes', 'cost_model': 'frozen-rates',
                  'cost_schedule_v5': {'version': 1, 'commission_rate': '0.0003',
                      'minimum_commission': '5', 'transfer_rate': '0.00001',
                      'stamp_rate': '0.0005'}, 'oos_start': oos_start, 'oos_end': oos_end}
        ledger = self.root / 'ledger.db'
        with closing(sqlite3.connect(ledger)) as conn, conn:
            conn.execute('CREATE TABLE ledger_runs_v5(run_id TEXT PRIMARY KEY, metadata TEXT NOT NULL)')
            conn.executemany('INSERT INTO ledger_runs_v5 VALUES (?,?)', [
                ('candidate', json.dumps({**common, 'strategy_version': 'tail-candidate',
                    'feature_spec_hash': feature_hash, 'events_sha256': 'b' * 64})),
                ('baseline', json.dumps({**common, 'strategy_version': 'frozen-baseline',
                    'events_sha256': 'c' * 64}))])
        ledger_hash = hashlib.sha256(ledger.read_bytes()).hexdigest()
        comparison = self.root / 'comparison.json'
        comparison.write_text(json.dumps({'version': 1, 'candidate_id': 'candidate',
            'baseline_id': 'baseline', 'passed': True, 'reasons': [],
            'ledger_snapshot_sha256': ledger_hash,
            'execution_verified': True, 'point_in_time_verified': True,
            'execution_evidence': {'candidate': {'issues': []}, 'baseline': {'issues': []}},
            'oos_start': oos_start, 'oos_end': oos_end,
            'oos_trading_days': 60, 'candidate_daily_net_expectancy': 0.001,
            'comparison': {'ci_low': 0.0001}}), encoding='utf-8')
        comparison_hash = hashlib.sha256(comparison.read_bytes()).hexdigest()
        reviews = {}
        for prefix, kind, decision in (
                ('annual_review', 'annual', ('passed', True)),
                ('regime_review', 'regime', ('passed', True)),
                ('multiple_testing_review', 'multiple_testing', ('passed', True)),
                ('manual_approval', 'manual_approval', ('approved', True))):
            review = self.root / f'{prefix}.json'
            review.write_text(json.dumps({'version': 1, 'kind': kind,
                'candidate_run_id': 'candidate', 'model_id': 'tail-candidate',
                'feature_spec_hash': feature_hash, 'ledger_snapshot_sha256': ledger_hash,
                'comparison_report_sha256': comparison_hash, decision[0]: decision[1],
                'reviewer': 'fixture-reviewer',
                'reviewed_at_beijing': '2026-04-01T09:00:00'}), encoding='utf-8')
            reviews[f'{prefix}_path'] = review.name
            reviews[f'{prefix}_sha256'] = hashlib.sha256(review.read_bytes()).hexdigest()
        path = self.root / 'model.json'
        path.write_text(json.dumps({'version': 2, 'model_id': 'tail-candidate',
            'candidate_run_id': 'candidate', 'baseline_run_id': 'baseline',
            'feature_spec_hash': feature_hash, 'oos_start': oos_start, 'oos_end': oos_end,
            'ledger_snapshot_path': ledger.name,
            'ledger_snapshot_sha256': ledger_hash,
            'comparison_report_path': comparison.name,
            'comparison_report_sha256': comparison_hash,
            **reviews,
            'ledger_comparison_passed': True,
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

    def test_default_gate_keeps_general_oos_requirement_without_old_g_hard_stop(self):
        self._day()
        report = audit_production_acceptance(
            self.receipts, self.snapshots, date(2026, 12, 2), date(2026, 12, 2),
            minimum_trading_days=1, trading_day_fn=lambda _: True)
        self.assertEqual(report['model_gate_reasons'],
                         ['尾盘模型尚无同一执行成本口径的独立样本外验证证据'])
        self.assertFalse(report['model_ready'])
        self.assertFalse(report['production_ready'])

    def test_complete_evidence_and_open_gate_pass(self):
        self._day()
        report = audit_production_acceptance(
            self.receipts, self.snapshots, date(2026, 12, 2), date(2026, 12, 2),
            minimum_trading_days=1, trading_day_fn=lambda _: True,
            model_evidence_path=self._evidence(), model_gate_reasons=[],
            shadow_db=self.root / 'missing-shadow.db',
            model_shadow_db=self.root / 'missing-model-shadow.db')
        self.assertTrue(report['production_ready'])
        self.assertEqual(report['shadow_maturity']['status'], 'unavailable')
        self.assertFalse(report['shadow_maturity']['execution_verified'])
        self.assertFalse(report['shadow_maturity']['costs_applied'])
        self.assertEqual(report['shadow_maturity']['start'], '2026-12-02')
        self.assertEqual(report['shadow_maturity']['end'], '2026-12-02')
        self.assertEqual(report['model_challenger_maturity']['status'], 'unavailable')
        self.assertFalse(report['model_challenger_maturity']['execution_verified'])
        self.assertFalse(report['model_challenger_maturity']['costs_applied'])
        self.assertFalse(report['model_challenger_maturity']['cost_sensitivity_applied'])

    def test_model_evidence_is_bound_to_frozen_artifacts(self):
        self._day()
        evidence_path = self._evidence()
        evidence_raw = evidence_path.read_bytes()
        annual = self.root / 'annual_review.json'
        annual_raw = annual.read_bytes()
        annual.write_text('{}', encoding='utf-8')
        report = audit_production_acceptance(
            self.receipts, self.snapshots, date(2026, 12, 2), date(2026, 12, 2),
            minimum_trading_days=1, trading_day_fn=lambda _: True,
            model_evidence_path=evidence_path, model_gate_reasons=[])
        self.assertFalse(report['model_ready'])
        self.assertTrue(any('分年度复核记录摘要不匹配' in reason
                            for reason in report['model_evidence_reasons']))
        annual.write_bytes(annual_raw)
        annual_record = json.loads(annual_raw)
        annual_record['reviewed_at_beijing'] = '2025-12-31T09:00:00'
        annual.write_text(json.dumps(annual_record), encoding='utf-8')
        evidence = json.loads(evidence_raw)
        evidence['annual_review_sha256'] = hashlib.sha256(annual.read_bytes()).hexdigest()
        evidence_path.write_text(json.dumps(evidence), encoding='utf-8')
        report = audit_production_acceptance(
            self.receipts, self.snapshots, date(2026, 12, 2), date(2026, 12, 2),
            minimum_trading_days=1, trading_day_fn=lambda _: True,
            model_evidence_path=evidence_path, model_gate_reasons=[])
        self.assertFalse(report['model_ready'])
        self.assertTrue(any('分年度复核记录未通过' in reason
                            for reason in report['model_evidence_reasons']))
        annual.write_bytes(annual_raw)
        evidence_path.write_bytes(evidence_raw)
        comparison = self.root / 'comparison.json'
        comparison.write_text('{}', encoding='utf-8')
        report = audit_production_acceptance(
            self.receipts, self.snapshots, date(2026, 12, 2), date(2026, 12, 2),
            minimum_trading_days=1, trading_day_fn=lambda _: True,
            model_evidence_path=evidence_path, model_gate_reasons=[])
        self.assertFalse(report['model_ready'])
        self.assertTrue(any('比较报告摘要不匹配' in reason
                            for reason in report['model_evidence_reasons']))
        evidence = json.loads(evidence_path.read_text(encoding='utf-8'))
        evidence['comparison_report_sha256'] = hashlib.sha256(comparison.read_bytes()).hexdigest()
        evidence_path.write_text(json.dumps(evidence), encoding='utf-8')
        report = audit_production_acceptance(
            self.receipts, self.snapshots, date(2026, 12, 2), date(2026, 12, 2),
            minimum_trading_days=1, trading_day_fn=lambda _: True,
            model_evidence_path=evidence_path, model_gate_reasons=[])
        self.assertFalse(report['model_ready'])
        self.assertIn('候选/基准比较报告版本无效', report['model_evidence_reasons'])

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

    def test_manual_execution_maturity_is_visible_but_not_a_release_gate(self):
        self._day()
        manual = self.root / 'manual.db'
        initialize_manual_ledger(manual, 'actual', '10000', '2026-12-02T09:00:00')
        report = audit_production_acceptance(
            self.receipts, self.snapshots, date(2026, 12, 2), date(2026, 12, 2),
            minimum_trading_days=1, trading_day_fn=lambda _: True,
            model_evidence_path=self._evidence(), model_gate_reasons=[],
            manual_ledger_db=manual, manual_ledger_id='actual')
        self.assertTrue(report['production_ready'])
        self.assertEqual(report['manual_execution_maturity']['status'], 'available')
        self.assertFalse(report['manual_execution_maturity']['evidence_complete'])
        self.assertFalse(report['manual_execution_maturity']['model_performance_inference_allowed'])


if __name__ == '__main__':
    unittest.main()
