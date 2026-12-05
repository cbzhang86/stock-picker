import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from core.pit_coverage_audit_v5 import audit_pit_coverage
from core.pit_universe_store import append_observed_statuses
from core.v5_universe_cache import append_universe


class PitCoverageAuditTests(unittest.TestCase):
    def _capture(self, universe, status, observed):
        rows = [
            {'code': '600000', 'name': '浦发银行', 'listed': True, 'st': False,
             'suspended': None, 'delisting': False},
            {'code': '600001', 'name': '*ST示例', 'listed': True, 'st': True,
             'suspended': None, 'delisting': False},
        ]
        source = 'fixture'
        append_observed_statuses(status, rows, observed_at=observed, source=source)
        append_universe(universe, ['600000'], observed_at=observed, source=source)

    def test_forward_and_historical_readiness_require_aligned_complete_snapshots(self):
        with tempfile.TemporaryDirectory() as directory:
            universe = Path(directory) / 'universe.db'
            status = Path(directory) / 'status.db'
            first = datetime(2026, 12, 3, 14, 28)
            second = datetime(2026, 12, 4, 14, 28)
            self._capture(universe, status, first)
            self._capture(universe, status, second)
            report = audit_pit_coverage(
                universe, status, as_of=second + timedelta(minutes=20),
                expected_sessions=[first.date(), second.date()], min_history_sessions=2)
            self.assertTrue(report['forward_selection_ready'])
            self.assertTrue(report['historical_research_ready'])
            self.assertEqual(report['latest_pair']['st_count'], 1)
            self.assertEqual(report['latest_pair']['suspension_known_count'], 0)

    def test_missing_status_store_is_reported_without_creating_it(self):
        with tempfile.TemporaryDirectory() as directory:
            universe = Path(directory) / 'universe.db'
            status = Path(directory) / 'missing.db'
            observed = datetime(2026, 12, 4, 14, 28)
            append_universe(universe, ['600000'], observed_at=observed, source='fixture')
            report = audit_pit_coverage(universe, status, as_of=observed)
            self.assertEqual(report['status'], 'status_observations_unavailable')
            self.assertFalse(report['forward_selection_ready'])
            self.assertFalse(status.exists())

    def test_filtered_snapshot_mismatch_is_not_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            universe = Path(directory) / 'universe.db'
            status = Path(directory) / 'status.db'
            observed = datetime(2026, 12, 4, 14, 28)
            append_observed_statuses(status, [{
                'code': '600000', 'name': '浦发银行', 'listed': True, 'st': False,
                'suspended': None, 'delisting': False}],
                observed_at=observed, source='fixture')
            append_universe(universe, ['600001'], observed_at=observed, source='fixture')
            report = audit_pit_coverage(universe, status, as_of=observed)
            self.assertFalse(report['forward_selection_ready'])
            self.assertFalse(report['latest_pair']['eligible_code_set_match'])


if __name__ == '__main__':
    unittest.main()
