import tempfile
import sqlite3
import unittest
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from core.intraday_oos_panel_v5 import build_t1_quote_panel, summarize_t1_quote_panel
from scripts.collect_intraday_quotes import store_snapshot


class IntradayOosPanelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'intraday.db'

    @staticmethod
    def calendar(day):
        return day.weekday() < 5

    def _snapshot(self, day, price, *, code='000001', eligible=True):
        compact = day.replace('-', '')
        frame = pd.DataFrame([{'code': code, 'name': '样本',
            'quote_time': compact + '145000', 'quote_received_at': day + 'T14:50:01',
            'price': price, 'pre_close': price - 0.1, 'open': price - 0.05,
            'high': price + 0.1, 'low': price - 0.2, 'pct_chg': 1.0,
            'volume': 100, 'amount': 100000, 'turnover': 1.2, 'volume_ratio': 1.1,
            'bid1_price': price - 0.01, 'bid1_qty_raw': 10,
            'ask1_price': price + 0.01, 'ask1_qty_raw': 20}])
        frame.attrs['expected_codes'] = 1
        universe = {'codes': [code], 'snapshot_id': 'u-' + day,
                    'observed_at': datetime.fromisoformat(day + 'T14:30:00'), 'source': 'test'}
        store_snapshot(self.path, frame, datetime.fromisoformat(day + 'T14:50:02'),
                       universe_snapshot=universe, scheduler_run_id='r-' + day,
                       decision_eligible=eligible, require_row_receipts=True)

    def test_pairs_only_the_next_trading_day_and_keeps_quote_basis_explicit(self):
        self._snapshot('2026-12-04', 10)
        self._snapshot('2026-12-07', 10.5)
        panel = build_t1_quote_panel(self.path, date(2026, 12, 4), date(2026, 12, 4),
                                     is_trading_day=self.calendar)
        self.assertEqual(len(panel), 1)
        row = panel.iloc[0]
        self.assertEqual(row['expected_exit_date'], date(2026, 12, 7))
        self.assertEqual(row['entry_ask1_price'], 10.01)
        self.assertEqual(row['exit_bid1_price'], 10.49)
        self.assertAlmostEqual(row['gross_quote_return'], 10.49 / 10.01 - 1)
        self.assertFalse(row['execution_verified'])
        self.assertFalse(panel.attrs['costs_applied'])
        summary = summarize_t1_quote_panel(panel)
        self.assertEqual((summary['entry_days'], summary['mature_rows']), (1, 1))
        self.assertFalse(summary['execution_verified'])

    def test_missing_t1_snapshot_retains_incomplete_cohort(self):
        self._snapshot('2026-12-04', 10)
        panel = build_t1_quote_panel(self.path, '2026-12-04', '2026-12-04',
                                     is_trading_day=self.calendar)
        self.assertEqual(len(panel), 1)
        self.assertTrue(pd.isna(panel.iloc[0]['label_end']))
        self.assertTrue(pd.isna(panel.iloc[0]['gross_quote_return']))

    def test_ineligible_snapshots_are_never_labels(self):
        self._snapshot('2026-12-04', 10)
        self._snapshot('2026-12-07', 10.5, eligible=False)
        panel = build_t1_quote_panel(self.path, '2026-12-04', '2026-12-04',
                                     is_trading_day=self.calendar)
        self.assertTrue(pd.isna(panel.iloc[0]['label_available_at']))

    def test_stale_source_time_or_missing_universe_fails_closed(self):
        self._snapshot('2026-12-04', 10)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE intraday_quotes_v5 SET source_time='20261204144700'")
        with self.assertRaisesRegex(ValueError, '入场行情'):
            build_t1_quote_panel(self.path, '2026-12-04', '2026-12-04',
                                 is_trading_day=self.calendar)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE intraday_quotes_v5 SET source_time='20261204145000'")
            conn.execute('DELETE FROM intraday_universe_refs_v5')
        with self.assertRaisesRegex(ValueError, '股票池来源'):
            build_t1_quote_panel(self.path, '2026-12-04', '2026-12-04',
                                 is_trading_day=self.calendar)

    def test_reading_missing_database_does_not_create_it(self):
        missing = self.path.with_name('missing.db')
        with self.assertRaises(FileNotFoundError):
            build_t1_quote_panel(missing, '2026-12-04', '2026-12-04',
                                 is_trading_day=self.calendar)
        self.assertFalse(missing.exists())


if __name__ == '__main__':
    unittest.main()
