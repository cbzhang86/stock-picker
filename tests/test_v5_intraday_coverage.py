import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

import pandas as pd
from core.intraday_coverage import audit_snapshot_coverage
from scripts.collect_intraday_quotes import store_snapshot


class CoverageTests(unittest.TestCase):
    def test_missing_day_stale_and_late_quotes_are_not_counted(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'quotes.db'
            rows = [{'code': '600000', 'quote_time': '20261110144930', 'price': 10,
                     'quote_received_at': '2026-11-10T14:49:44',
                     'volume': 1, 'amount': 1000, 'bid1_price': 9.99,
                     'bid1_qty_raw': 1, 'ask1_price': 10, 'ask1_qty_raw': 1},
                    {'code': '000001', 'quote_time': '20261110144000',
                     'quote_received_at': '2026-11-10T14:49:44', 'price': 10,
                     'volume': 1, 'amount': 1000, 'bid1_price': 9.99,
                     'bid1_qty_raw': 1, 'ask1_price': 10, 'ask1_qty_raw': 1}]
            frame = pd.DataFrame(rows)
            frame.attrs['expected_codes'] = 2
            store_snapshot(path, frame, datetime(2026, 11, 10, 14, 49, 45))
            frame['quote_time'] = '20261110145000'
            store_snapshot(path, frame, datetime(2026, 11, 10, 14, 50, 1))
            result = audit_snapshot_coverage(path, [date(2026, 11, 9), date(2026, 11, 10)])
            self.assertIsNone(result[0]['fresh_coverage'])
            self.assertEqual(result[1]['fresh_codes'], 1)
            self.assertEqual(result[1]['fresh_coverage'], 0.5)

    def test_missing_database_is_not_created(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'missing.db'
            with self.assertRaises(sqlite3.OperationalError):
                audit_snapshot_coverage(path, [date(2026, 11, 10)])
            self.assertFalse(path.exists())
