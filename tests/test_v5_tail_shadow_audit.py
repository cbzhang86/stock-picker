import tempfile
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pandas as pd

from core.tail_shadow_audit_v5 import audit_tail_shadow_collection, audit_tail_shadow_history
from core.tail_shadow_v5 import record_tail_shadow
from scripts.collect_intraday_quotes import store_snapshot


class TailShadowAuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.intraday = root / 'quotes.db'
        self.shadow = root / 'shadow.db'
        self.at = datetime(2026, 12, 3, 14, 50, 2)
        self.frame = pd.DataFrame([
            {'code': '000001', 'name': '甲公司', 'quote_time': '20261203145000',
             'quote_received_at': '2026-12-03T14:50:01', 'price': 10,
             'high': 10.1, 'low': 9.5, 'pct_chg': 2, 'volume': 100,
             'amount': 1000, 'bid1_price': 9.99, 'bid1_qty_raw': 1,
             'ask1_price': 10.01, 'ask1_qty_raw': 2},
            {'code': '000002', 'name': '乙公司', 'quote_time': '20261203145000',
             'quote_received_at': '2026-12-03T14:50:01', 'price': 9.6,
             'high': 10.2, 'low': 9.5, 'pct_chg': -2, 'volume': 100,
             'amount': 1000, 'bid1_price': 9.59, 'bid1_qty_raw': 1,
             'ask1_price': 9.61, 'ask1_qty_raw': 2},
        ])
        self.frame.attrs['expected_codes'] = 2

    def _snapshot(self, eligible=True):
        store_snapshot(self.intraday, self.frame, self.at,
                       universe_snapshot={'codes': ['000001', '000002'],
                           'snapshot_id': 'u1',
                           'observed_at': datetime(2026, 12, 3, 14, 30),
                           'source': 'test'}, scheduler_run_id='run-1',
                       decision_eligible=eligible, require_row_receipts=True)

    def test_verified_shadow_collection(self):
        self._snapshot()
        record_tail_shadow(self.shadow, self.frame, self.at,
                           scheduler_run_id='run-1', snapshot_received_at=self.at)
        result = audit_tail_shadow_collection(self.intraday, self.shadow, 'run-1')
        self.assertEqual(result['status'], 'verified')
        self.assertEqual(result['score_rows'], 4)
        with closing(sqlite3.connect(self.shadow)) as conn, conn:
            conn.execute('UPDATE tail_shadow_scores_v5 SET score=score+0.01 WHERE rank=1')
        result = audit_tail_shadow_collection(self.intraday, self.shadow, 'run-1')
        self.assertEqual(result['status'], 'score_replay_mismatch')

    def test_scores_from_a_different_frame_cannot_verify(self):
        self._snapshot()
        altered = self.frame.copy()
        altered.loc[0, 'pct_chg'] = -5
        record_tail_shadow(self.shadow, altered, self.at,
                           scheduler_run_id='run-1', snapshot_received_at=self.at)
        result = audit_tail_shadow_collection(self.intraday, self.shadow, 'run-1')
        self.assertEqual(result['status'], 'score_replay_mismatch')

    def test_modified_feature_spec_cannot_remain_verified(self):
        self._snapshot()
        record_tail_shadow(self.shadow, self.frame, self.at,
                           scheduler_run_id='run-1', snapshot_received_at=self.at)
        with closing(sqlite3.connect(self.shadow)) as conn, conn:
            original = conn.execute(
                'SELECT feature_spec_json FROM tail_shadow_runs_v5').fetchone()[0]
            conn.execute("UPDATE tail_shadow_runs_v5 SET feature_spec_json='{}'")
        result = audit_tail_shadow_collection(self.intraday, self.shadow, 'run-1')
        self.assertEqual(result['status'], 'feature_spec_invalid')
        with closing(sqlite3.connect(self.shadow)) as conn, conn:
            conn.execute('UPDATE tail_shadow_runs_v5 SET feature_spec_json=?', (original,))
            conn.execute("UPDATE tail_shadow_scores_v5 SET score='nan' WHERE rank=1")
        result = audit_tail_shadow_collection(self.intraday, self.shadow, 'run-1')
        self.assertEqual(result['status'], 'score_rows_invalid')

    def test_ineligible_snapshot_does_not_require_shadow(self):
        self._snapshot(eligible=False)
        result = audit_tail_shadow_collection(self.intraday, self.shadow, 'run-1')
        self.assertEqual(result['status'], 'not_applicable')

    def test_missing_shadow_fails_visible(self):
        self._snapshot()
        result = audit_tail_shadow_collection(self.intraday, self.shadow, 'run-1')
        self.assertEqual(result['status'], 'shadow_database_unavailable')
        with self.assertRaisesRegex(ValueError, '影子历史数据库不可用'):
            audit_tail_shadow_history(self.intraday, self.shadow,
                                      self.at.date(), self.at.date())

    def test_history_rejects_an_eligible_snapshot_without_scores(self):
        self._snapshot()
        # Create the independent shadow schema but deliberately omit this run.
        empty = self.frame.copy()
        record_tail_shadow(self.shadow, empty, self.at,
                           scheduler_run_id='another-run', snapshot_received_at=self.at)
        rows = audit_tail_shadow_history(self.intraday, self.shadow,
                                         self.at.date(), self.at.date())
        status = {row['scheduler_run_id']: row['status'] for row in rows}
        self.assertEqual(status['run-1'], 'shadow_run_missing')
        self.assertEqual(status['another-run'], 'snapshot_missing')


if __name__ == '__main__':
    unittest.main()
