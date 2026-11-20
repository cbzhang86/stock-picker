import tempfile
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
import pandas as pd
from core.pit_minute_store_v5 import append_minutes, minutes_as_of
from scripts.collect_v5_sina_minutes import fetch_minutes


class MinuteStoreTests(unittest.TestCase):
    def test_download_does_not_backdate_availability(self):
        at = datetime(2026, 11, 16, 18)
        frame = pd.DataFrame([{'market_time': '2026-11-10 14:50:00', 'open': 10, 'high': 10,
                               'low': 10, 'close': 10, 'volume': 100, 'amount': 1000}])
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'minute.db'
            append_minutes(path, '600000', frame, source='fixture', retrieved_at=at)
            self.assertTrue(minutes_as_of(path, '600000', as_of=at-timedelta(seconds=1), source='fixture').empty)
            result = minutes_as_of(path, '600000', as_of=at, source='fixture')
            self.assertEqual(len(result), 1)
            self.assertEqual(result.iloc[0]['time_semantics'], 'provider_label_unverified')
            self.assertEqual(result.iloc[0]['adjustment'], 'source_unverified')
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("UPDATE minute_snapshots_v5 SET adjustment='none'")
            legacy = minutes_as_of(path, '600000', as_of=at, source='fixture').iloc[0]
            self.assertEqual(legacy['adjustment_recorded'], 'none')
            self.assertEqual(legacy['adjustment'], 'source_unverified')
            revised = frame.copy()
            revised[['open', 'high', 'low', 'close']] = 11
            append_minutes(path, '600000', revised, source='fixture', retrieved_at=at+timedelta(minutes=1))
            append_minutes(path, '600000', frame, source='other', retrieved_at=at+timedelta(minutes=2))
            self.assertEqual(minutes_as_of(path, '600000', as_of=at+timedelta(minutes=3), source='fixture').iloc[0]['close'], 11)
            self.assertEqual(minutes_as_of(path, '600000', as_of=at, source='fixture').iloc[0]['close'], 10)
            with self.assertRaises(ValueError):
                append_minutes(path, '600000', frame, source='fixture', retrieved_at=at)
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("INSERT INTO minute_snapshots_v5 SELECT 'conflict',code,source,retrieved_at,frequency,adjustment,time_semantics,volume_unit,amount_unit FROM minute_snapshots_v5 WHERE code='600000' AND source='fixture' ORDER BY retrieved_at DESC LIMIT 1")
            with self.assertRaises(ValueError):
                minutes_as_of(path, '600000', as_of=at+timedelta(minutes=3), source='fixture')
            frame.loc[0, 'market_time'] = '2026-11-17 14:50:00'
            with self.assertRaises(ValueError):
                append_minutes(path, '600000', frame, source='fixture', retrieved_at=at)

    def test_source_requests_one_minute_with_timeout(self):
        response = Mock(text='=([{ "day":"2026-11-10 14:50:00", "close":"10" }]);')
        getter = Mock(return_value=response)
        result = fetch_minutes('600000', get=getter)
        self.assertEqual(result.iloc[0]['market_time'], '2026-11-10 14:50:00')
        self.assertEqual(getter.call_args.kwargs['params']['scale'], '1')
        self.assertEqual(getter.call_args.kwargs['timeout'], 10)
