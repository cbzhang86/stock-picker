import tempfile
import sqlite3
from contextlib import closing
import unittest
from datetime import datetime, date, timedelta
from pathlib import Path
import pandas as pd
from core.v5_kline_cache import append_snapshot, read_snapshot


class ProvenanceCacheTests(unittest.TestCase):
    def test_snapshot_is_immutable_and_not_visible_before_retrieval(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'bars.db'
            dates = pd.bdate_range(end='2026-11-09', periods=20)
            bars = pd.DataFrame({'date': dates, 'open': 10, 'high': 11, 'low': 9,
                                 'close': 10, 'volume': 100})
            received = datetime(2026, 11, 10, 9, 0)
            append_snapshot(path, '600000', bars, source='test', retrieved_at=received, required_date=date(2026, 11, 9))
            self.assertIsNone(read_snapshot(path, '600000', as_of=received - timedelta(seconds=1),
                                            required_date=date(2026, 11, 9), start_date='2026-10-01'))
            out = read_snapshot(path, '600000', as_of=received,
                                required_date=date(2026, 11, 9), start_date='2026-10-01')
            self.assertEqual(len(out), 20)
            self.assertEqual(out.attrs['v5_provenance']['source'], 'test')
            with self.assertRaisesRegex(ValueError, '冲突'):
                append_snapshot(path, '600000', bars, source='other', retrieved_at=received, required_date=date(2026, 11, 9))
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("INSERT INTO kline_snapshots_v5 SELECT 'conflict',code,source,retrieved_at,required_date,adjustment,volume_unit,amount_unit FROM kline_snapshots_v5 LIMIT 1")
            with self.assertRaisesRegex(ValueError, '冲突'):
                read_snapshot(path, '600000', as_of=received, required_date=date(2026, 11, 9), start_date='2026-10-01')
            self.assertIsNone(read_snapshot(path, '600000', as_of=received,
                                           required_date=date(2026, 11, 10), start_date='2026-10-01'))

    def test_rejects_incomplete_today_and_invalid_bars(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'bars.db'
            bars = pd.DataFrame({'date': [datetime(2026, 11, 10)], 'open': [10], 'high': [11],
                                 'low': [9], 'close': [10], 'volume': [100]})
            with self.assertRaises(ValueError):
                append_snapshot(path, '600000', bars, source='test', retrieved_at=datetime(2026, 11, 10, 14, 50), required_date=date(2026, 11, 10))
            bars.loc[0, 'high'] = 1
            with self.assertRaises(ValueError):
                append_snapshot(path, '600000', bars, source='test', retrieved_at=datetime(2026, 11, 10, 16), required_date=date(2026, 11, 10))
