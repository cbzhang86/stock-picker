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

    def test_forward_research_features_are_preserved_without_imputation(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / 'features.db')
            frame = pd.DataFrame([{'code': '000001', 'name': '平安银行',
                                   'quote_time': '20261110144900',
                                   'quote_received_at': '2026-11-10T14:49:04',
                                   'price': 10, 'pre_close': 9.8, 'open': 9.9,
                                   'high': 10.1, 'low': 9.7, 'pct_chg': 2.04,
                                   'volume': 100, 'amount': 100000, 'turnover': 1.2,
                                   'volume_ratio': None, 'bid1_price': 9.99,
                                   'bid1_qty_raw': 12, 'ask1_price': 10.01,
                                   'ask1_qty_raw': 20}])
            frame.attrs['expected_codes'] = 1
            store_snapshot(path, frame, datetime(2026, 11, 10, 14, 49, 5))
            with closing(sqlite3.connect(path)) as conn:
                row = conn.execute('''SELECT name,pre_close,open,high,low,pct_chg,
                                      turnover,volume_ratio FROM intraday_quotes_v5''').fetchone()
            self.assertEqual(row[:7], ('平安银行', 9.8, 9.9, 10.1, 9.7, 2.04, 1.2))
            self.assertIsNone(row[7])

    def test_existing_quote_schema_is_migrated_additively(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / 'legacy.db')
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('''CREATE TABLE intraday_quotes_v5 (
                    received_at TEXT NOT NULL, code TEXT NOT NULL, source_time TEXT NOT NULL,
                    quote_received_at TEXT, price REAL NOT NULL, volume REAL NOT NULL,
                    amount REAL NOT NULL, bid1_price REAL, bid1_qty_raw REAL,
                    ask1_price REAL, ask1_qty_raw REAL, PRIMARY KEY(received_at,code))''')
            frame = pd.DataFrame([{'code': '000001', 'quote_time': '20261110144900',
                                   'price': 10, 'volume': 100, 'amount': 100000,
                                   'bid1_price': 9.99, 'bid1_qty_raw': 12,
                                   'ask1_price': 10.01, 'ask1_qty_raw': 20}])
            frame.attrs['expected_codes'] = 1
            store_snapshot(path, frame, datetime(2026, 11, 10, 14, 49, 5))
            with closing(sqlite3.connect(path)) as conn:
                columns = {row[1] for row in conn.execute('PRAGMA table_info(intraday_quotes_v5)')}
                self.assertTrue({'name', 'pre_close', 'open', 'high', 'low', 'pct_chg',
                                 'turnover', 'volume_ratio'} <= columns)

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
