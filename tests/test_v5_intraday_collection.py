import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
import pandas as pd
from scripts.collect_intraday_quotes import store_snapshot
from core.intraday_store import read_quote_history
from core.intraday_features import same_time_amount_deviation


class IntradayCollectionTests(unittest.TestCase):
    def test_preserves_source_and_receipt_times_without_overwriting(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / 'quotes.db')
            frame = pd.DataFrame([{'code': '000001', 'quote_time': '20261110144900',
                                   'quote_received_at': '2026-11-10T14:49:04',
                                   'price': 10, 'volume': 100, 'amount': 100000,
                                   'bid1_price': 9.99, 'bid1_qty_raw': 12,
                                   'ask1_price': 10.01, 'ask1_qty_raw': 20}])
            frame.attrs['expected_codes'] = 1
            at = datetime(2026, 11, 10, 14, 49, 5)
            universe = {'codes': ['000001'], 'snapshot_id': 'u1', 'source': 'test',
                        'observed_at': datetime(2026, 11, 10, 14, 30)}
            self.assertEqual(store_snapshot(path, frame, at, universe_snapshot=universe), 1)
            with self.assertRaises(sqlite3.IntegrityError):
                store_snapshot(path, frame, at)
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute('select received_at,source_time from intraday_quotes_v5').fetchone(),
                                 ('2026-11-10T14:49:05', '20261110144900'))
                self.assertEqual(conn.execute('select quote_received_at from intraday_quotes_v5').fetchone()[0],
                                 '2026-11-10T14:49:04')
                self.assertEqual(conn.execute('select depth_unit from intraday_snapshots_v5').fetchone()[0], 'source_native_unknown')
                self.assertEqual(conn.execute('select universe_id from intraday_universe_refs_v5').fetchone()[0], 'u1')
            with self.assertRaises(ValueError):
                store_snapshot(path, frame, at, universe_snapshot={**universe, 'codes': ['600000']})
            late = frame.copy()
            late.loc[0, 'quote_time'] = '20261110144930'
            late.loc[0, 'amount'] = 999999
            store_snapshot(path, late, datetime(2026, 11, 10, 14, 51))
            observed = read_quote_history(path, '000001', '2026-11-10', datetime(2026, 11, 10, 14, 50))
            self.assertEqual(len(observed), 1)
            self.assertEqual(observed.iloc[0]['amount'], 100000)
            self.assertEqual(observed.iloc[0]['amount_unit'], 'CNY_from_10000_CNY')
            self.assertEqual(observed.iloc[0]['received_at'], '2026-11-10T14:49:04')

    def test_missing_history_does_not_create_database(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'missing.db'
            with self.assertRaises(sqlite3.OperationalError):
                read_quote_history(path, '000001', '2026-11-10', datetime(2026, 11, 10, 14, 50))
            self.assertFalse(path.exists())

    def test_recorded_history_feeds_same_time_research_without_future(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'quotes.db'
            days = pd.bdate_range(end='2026-11-10', periods=31)
            for day in days:
                frame = pd.DataFrame([{'code': '000001', 'quote_time': day.strftime('%Y%m%d') + '144900',
                                       'price': 10, 'volume': 100, 'amount': 500 if day == days[-1] else 1000,
                                       'bid1_price': 9.99, 'bid1_qty_raw': 12,
                                       'ask1_price': 10.01, 'ask1_qty_raw': 20}])
                frame.attrs['expected_codes'] = 1
                store_snapshot(path, frame, day.to_pydatetime().replace(hour=14, minute=49, second=5))
            at = datetime(2026, 11, 10, 14, 50)
            quotes = read_quote_history(path, '000001', days[0], at)
            result = same_time_amount_deviation(quotes, at, days[:-1].date)
            self.assertEqual(result['history_days'], 30)
            self.assertLess(result['deviation'], 0)
