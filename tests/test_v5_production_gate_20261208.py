"""Regression tests for the V5 production gate and model-release publisher (2026-12-08)."""
import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock

from core.model_release_evidence_v5 import audit_model_release_evidence
from scripts.publish_model_release_evidence import publish_model_release_evidence
from scripts.run_v5_scheduler_daemon import (daemon_tick,
                                             production_gate_decision)


def _reviewed_evidence(root):
    """Build a fully human-reviewed evidence package reusing the acceptance fixture schema."""
    feature_hash = 'a' * 64
    oos_start, oos_end = '2026-01-01', '2026-03-31'
    common = {'data_source': 'fixture', 'data_hash': 'd' * 64,
              'execution_model': 'verified-quotes', 'cost_model': 'frozen-rates',
              'cost_schedule_v5': {'version': 1, 'commission_rate': '0.0003',
                  'minimum_commission': '5', 'transfer_rate': '0.00001',
                  'stamp_rate': '0.0005'}, 'oos_start': oos_start, 'oos_end': oos_end}
    ledger = root / 'ledger.db'
    with closing(sqlite3.connect(ledger)) as conn, conn:
        conn.execute('CREATE TABLE ledger_runs_v5(run_id TEXT PRIMARY KEY, metadata TEXT NOT NULL)')
        conn.executemany('INSERT INTO ledger_runs_v5 VALUES (?,?)', [
            ('candidate', json.dumps({**common, 'strategy_version': 'tail-candidate',
                'feature_spec_hash': feature_hash, 'events_sha256': 'b' * 64})),
            ('baseline', json.dumps({**common, 'strategy_version': 'frozen-baseline',
                'events_sha256': 'c' * 64}))])
    ledger_hash = hashlib.sha256(ledger.read_bytes()).hexdigest()
    comparison = root / 'comparison.json'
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
        review = root / (prefix + '.json')
        review.write_text(json.dumps({'version': 1, 'kind': kind,
            'candidate_run_id': 'candidate', 'model_id': 'tail-candidate',
            'feature_spec_hash': feature_hash, 'ledger_snapshot_sha256': ledger_hash,
            'comparison_report_sha256': comparison_hash, decision[0]: decision[1],
            'reviewer': 'fixture-reviewer',
            'reviewed_at_beijing': '2026-04-01T09:00:00'}), encoding='utf-8')
        reviews[prefix + '_path'] = review.name
        reviews[prefix + '_sha256'] = hashlib.sha256(review.read_bytes()).hexdigest()
    path = root / 'model.json'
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


class ProductionGateDecisionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'acceptance.json'
        self.now = datetime(2026, 12, 8, 14, 50)

    def _write(self, **overrides):
        report = {'version': 1, 'start': '2026-12-01', 'end': '2026-12-08',
                  'reference_service_ready': True, 'formal_data_ready': True,
                  'model_ready': True, 'production_ready': True}
        report.update(overrides)
        self.path.write_text(json.dumps(report), encoding='utf-8')
        return report

    def test_missing_acceptance_blocks(self):
        blocked, detail = production_gate_decision(self.now, path=self.path,
                                                   gate_enabled=True)
        self.assertTrue(blocked)
        self.assertEqual(detail['reason'], 'acceptance_missing')

    def test_production_ready_false_blocks_with_reasons(self):
        self._write(production_ready=False, model_ready=False,
                    model_evidence_reasons=['尚未人工批准模型放行'],
                    model_gate_reasons=['gate'])
        blocked, detail = production_gate_decision(self.now, path=self.path,
                                                   gate_enabled=True)
        self.assertTrue(blocked)
        self.assertIn('model_ready_false', detail['reasons'])
        self.assertTrue(any('尚未人工批准' in r for r in detail['reasons']))

    def test_production_ready_true_passes(self):
        self._write()
        blocked, detail = production_gate_decision(self.now, path=self.path,
                                                   gate_enabled=True)
        self.assertFalse(blocked)
        self.assertEqual(detail['reason'], 'ready')
        self.assertTrue(detail['flags']['production_ready'])

    def test_gate_disabled_passes(self):
        blocked, detail = production_gate_decision(self.now, path=self.path,
                                                   gate_enabled=False)
        self.assertFalse(blocked)
        self.assertEqual(detail['reason'], 'disabled')

    def test_config_flag_false_disables_gate(self):
        cfg = self.root / 'config.yml'
        cfg.write_text('maintenance:' + chr(10) + '  v5_production_gate: false' + chr(10), encoding='utf-8')
        blocked, detail = production_gate_decision(self.now, path=self.path,
                                                   config_path=cfg)
        self.assertFalse(blocked)
        self.assertEqual(detail['reason'], 'disabled')

    def test_stale_snapshot_is_refreshed_before_decision(self):
        calls = []

        def refresh():
            calls.append(1)
            self._write()

        blocked, detail = production_gate_decision(self.now, path=self.path,
                                                   gate_enabled=True,
                                                   snapshot_fn=refresh)
        self.assertFalse(blocked)
        self.assertEqual(len(calls), 1)


class DaemonGateIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'data' / 'cache').mkdir(parents=True)
        (self.root / 'receipts').mkdir()
        (self.root / 'logs').mkdir()
        self.now = datetime(2026, 12, 8, 14, 50)

    def test_blocked_gate_prevents_run(self):
        run_fn = MagicMock(return_value=(0, {'run_id': 'x', 'outcome': 'briefing_ready'}))
        action, detail = daemon_tick(
            self.now, root=self.root, receipts_dir=self.root / 'receipts',
            logs_dir=self.root / 'logs', run_fn=run_fn,
            trading_day_fn=lambda _: True,
            production_gate_fn=lambda _: (True, {'reason': 'production_not_ready'}),
            now_fn=lambda: self.now)
        self.assertEqual(action, 'production_gate_blocked')
        self.assertEqual(detail['reason'], 'production_not_ready')
        run_fn.assert_not_called()

    def test_passing_gate_allows_run(self):
        run_fn = MagicMock(return_value=(0, {'run_id': 'x', 'outcome': 'briefing_ready'}))
        action, detail = daemon_tick(
            self.now, root=self.root, receipts_dir=self.root / 'receipts',
            logs_dir=self.root / 'logs', run_fn=run_fn,
            trading_day_fn=lambda _: True,
            production_gate_fn=lambda _: (False, {'reason': 'ready'}),
            now_fn=lambda: self.now)
        self.assertEqual(action, 'run')
        self.assertEqual(detail['run_id'], 'x')
        run_fn.assert_called_once()


class ModelReleasePublisherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_publishes_reviewed_draft_and_reaudits(self):
        draft = _reviewed_evidence(self.root)
        ready, reasons, _ = audit_model_release_evidence(draft, minimum_oos_days=60)
        self.assertTrue(ready, reasons)
        output = self.root / 'published' / 'v5_model_release_evidence.json'
        publish_model_release_evidence(draft, output, minimum_oos_days=60)
        self.assertTrue(output.exists())
        ready, reasons, _ = audit_model_release_evidence(output, minimum_oos_days=60)
        self.assertTrue(ready, reasons)
        record = json.loads(output.read_text(encoding='utf-8'))
        for key in ('ledger_snapshot_path', 'comparison_report_path',
                    'annual_review_path', 'regime_review_path',
                    'multiple_testing_review_path', 'manual_approval_path'):
            self.assertTrue(Path(record[key]).is_file(), key)

    def test_refuses_incomplete_draft(self):
        draft = _reviewed_evidence(self.root)
        record = json.loads(draft.read_text(encoding='utf-8'))
        record['manual_release_approved'] = False
        draft.write_text(json.dumps(record), encoding='utf-8')
        with self.assertRaises(ValueError):
            publish_model_release_evidence(
                draft, self.root / 'out.json', minimum_oos_days=60)

    def test_refuses_overwrite_without_replace(self):
        draft = _reviewed_evidence(self.root)
        output = self.root / 'out.json'
        publish_model_release_evidence(draft, output, minimum_oos_days=60)
        with self.assertRaises(FileExistsError):
            publish_model_release_evidence(draft, output, minimum_oos_days=60)


if __name__ == '__main__':
    unittest.main()
