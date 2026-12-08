import tempfile
import sqlite3
from contextlib import closing
import unittest
from datetime import datetime, date, timedelta
from pathlib import Path
import pandas as pd
from core.v5_kline_cache import (append_snapshot, append_snapshots,
                                 read_snapshot, read_snapshots)


class ProvenanceCacheTests(unittest.TestCase):
    @staticmethod
    def _bars(end='2026-11-09', periods=30, amount=1000.0):
        dates = pd.bdate_range(end=end, periods=periods)
        return pd.DataFrame({'date': dates, 'open': 10, 'high': 11, 'low': 9,
                             'close': 10, 'volume': 100,
                             'amount': amount, 'preclose': 10})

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

    def test_baostock_bulk_snapshots_are_atomic_and_have_official_units(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'bars.db'
            observed = datetime(2026, 11, 10, 9)
            frames = {'600000': self._bars(), '000001': self._bars()}
            ids = append_snapshots(path, frames, source='baostock',
                                   retrieved_at=observed,
                                   required_date=date(2026, 11, 9))
            self.assertEqual(set(ids), set(frames))
            result = read_snapshots(
                path, as_of=observed, required_date=date(2026, 11, 9),
                start_date='2026-09-01', source='baostock')
            self.assertEqual(set(result), set(frames))
            self.assertEqual(result['600000'].attrs['v5_provenance']['volume_unit'],
                             'shares')
            self.assertEqual(result['600000'].attrs['v5_provenance']['amount_unit'],
                             'CNY')
            self.assertEqual(result['600000'].attrs['v5_provenance']['return_reference'],
                             'provider_preclose')
            self.assertTrue((result['600000']['preclose'] == 10).all())

            broken = {'600000': self._bars(), '000001': self._bars()}
            broken['000001'].loc[0, 'high'] = 1
            with self.assertRaises(ValueError):
                append_snapshots(path, broken, source='baostock',
                                 retrieved_at=observed + timedelta(minutes=1),
                                 required_date=date(2026, 11, 9))
            with closing(sqlite3.connect(path)) as conn:
                count = conn.execute(
                    'select count(*) from kline_snapshots_v5').fetchone()[0]
            self.assertEqual(count, 2)

    def test_legacy_snapshot_without_preclose_remains_explicitly_unverified(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'bars.db'
            observed = datetime(2026, 11, 10, 9)
            append_snapshot(path, '600000', self._bars().drop(columns='preclose'),
                            source='baostock', retrieved_at=observed,
                            required_date=date(2026, 11, 9))
            result = read_snapshot(path, '600000', as_of=observed,
                                   required_date=date(2026, 11, 9),
                                   start_date='2026-09-01')
            self.assertTrue(result['preclose'].isna().all())
            self.assertEqual(result.attrs['v5_provenance']['return_reference'],
                             'unverified_previous_row_close')

    def test_bulk_reader_rejects_same_time_conflict(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'bars.db'
            observed = datetime(2026, 11, 10, 9)
            append_snapshot(path, '600000', self._bars(), source='baostock',
                            retrieved_at=observed,
                            required_date=date(2026, 11, 9))
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("INSERT INTO kline_snapshots_v5 SELECT 'conflict',code,source,retrieved_at,required_date,adjustment,volume_unit,amount_unit FROM kline_snapshots_v5")
            with self.assertRaisesRegex(ValueError, '冲突'):
                read_snapshots(path, as_of=observed,
                               required_date=date(2026, 11, 9),
                               start_date='2026-09-01', source='baostock')
