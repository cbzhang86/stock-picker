import tempfile
import sqlite3
import unittest
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from core.intraday_oos_panel_v5 import build_t1_quote_panel
from core.tail_shadow_evaluation_v5 import join_shadow_scores, summarize_shadow_models
from core.tail_shadow_v5 import record_tail_shadow
from scripts.collect_intraday_quotes import store_snapshot


class TailShadowEvaluationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.quotes = root / 'quotes.db'
        self.shadow = root / 'shadow.db'

    @staticmethod
    def calendar(day):
        return day.weekday() < 5

    def _frame(self, day, prices):
        compact = day.replace('-', '')
        rows = []
        for index, price in enumerate(prices, 1):
            rows.append({'code': f'{index:06d}', 'name': f'样本{index}',
                'quote_time': compact + '145000',
                'quote_received_at': day + 'T14:50:01', 'price': price,
                'pre_close': 10, 'open': 10, 'high': max(price, 10) + 0.1,
                'low': min(price, 10) - 0.1, 'pct_chg': (price / 10 - 1) * 100,
                'volume': 100, 'amount': 100000, 'turnover': 1, 'volume_ratio': 1,
                'bid1_price': price - 0.01, 'bid1_qty_raw': 10,
                'ask1_price': price + 0.01, 'ask1_qty_raw': 10})
        frame = pd.DataFrame(rows)
        frame.attrs['expected_codes'] = len(frame)
        return frame

    def _store(self, day, prices, run_id):
        frame = self._frame(day, prices)
        codes = frame['code'].tolist()
        received = datetime.fromisoformat(day + 'T14:50:02')
        store_snapshot(self.quotes, frame, received,
                       universe_snapshot={'codes': codes, 'snapshot_id': 'u-' + day,
                           'observed_at': datetime.fromisoformat(day + 'T14:30:00'),
                           'source': 'test'},
                       scheduler_run_id=run_id, decision_eligible=True,
                       require_row_receipts=True)
        return frame, received

    def test_join_keeps_frozen_scores_and_only_complete_top_cohorts_mature(self):
        entry, received = self._store('2026-12-04', [10.2, 9.8], 'run-entry')
        record_tail_shadow(self.shadow, entry, received,
                           scheduler_run_id='run-entry', snapshot_received_at=received)
        self._store('2026-12-07', [10.4, 9.7], 'run-exit')
        panel = build_t1_quote_panel(self.quotes, date(2026, 12, 4), date(2026, 12, 4),
                                     is_trading_day=self.calendar)
        joined = join_shadow_scores(self.shadow, panel)
        self.assertEqual(len(joined), 4)
        self.assertTrue(joined['cohort_present'].all())
        summary = summarize_shadow_models(joined, top_n=1)
        self.assertEqual(set(summary['mature_cohorts']), {1})
        self.assertFalse(summary['execution_verified'].any())
        too_wide = summarize_shadow_models(joined, top_n=3)
        self.assertEqual(set(too_wide['mature_cohorts']), {0})

    def test_missing_exit_is_retained_as_immature_not_zero(self):
        entry, received = self._store('2026-12-04', [10.2, 9.8], 'run-entry')
        record_tail_shadow(self.shadow, entry, received,
                           scheduler_run_id='run-entry', snapshot_received_at=received)
        panel = build_t1_quote_panel(self.quotes, '2026-12-04', '2026-12-04',
                                     is_trading_day=self.calendar)
        joined = join_shadow_scores(self.shadow, panel)
        summary = summarize_shadow_models(joined, top_n=1)
        self.assertEqual(set(summary['mature_cohorts']), {0})
        self.assertTrue(summary['mean_gross_quote_return'].isna().all())

    def test_modified_feature_spec_cannot_enter_evaluation(self):
        entry, received = self._store('2026-12-04', [10.2, 9.8], 'run-entry')
        record_tail_shadow(self.shadow, entry, received,
                           scheduler_run_id='run-entry', snapshot_received_at=received)
        with closing(sqlite3.connect(self.shadow)) as conn, conn:
            original = conn.execute(
                'SELECT feature_spec_hash FROM tail_shadow_runs_v5').fetchone()[0]
            conn.execute("UPDATE tail_shadow_runs_v5 SET feature_spec_hash='broken'")
        panel = build_t1_quote_panel(self.quotes, '2026-12-04', '2026-12-04',
                                     is_trading_day=self.calendar)
        with self.assertRaisesRegex(ValueError, '规范摘要'):
            join_shadow_scores(self.shadow, panel)
        with closing(sqlite3.connect(self.shadow)) as conn, conn:
            conn.execute('UPDATE tail_shadow_runs_v5 SET feature_spec_hash=?', (original,))
            conn.execute("UPDATE tail_shadow_scores_v5 SET score='bad' WHERE rank=1")
        with self.assertRaisesRegex(ValueError, '评分行'):
            join_shadow_scores(self.shadow, panel)


if __name__ == '__main__':
    unittest.main()
