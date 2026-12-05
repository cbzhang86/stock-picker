import tempfile
import sqlite3
from contextlib import closing
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from core.v5_universe_cache import append_universe, read_universe


class UniverseCacheTests(unittest.TestCase):
    def test_default_cache_is_relative_to_project_not_working_directory(self):
        from scripts import prewarm_v5_universe
        before = datetime(2026, 11, 16, 14, 20)
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / 'data' / 'cache').mkdir(parents=True)
            with patch.object(prewarm_v5_universe, 'PROJECT_ROOT', d), \
                 patch('sys.argv', ['prewarm_v5_universe.py']), \
                 patch('core.trading_calendar.beijing_now', return_value=before), \
                 patch('core.trading_calendar.is_trading_day_readonly', return_value=True), \
                 patch('core.data_engine.DataEngine', return_value=Mock()), \
                 patch('core.data_engine.close_thread_conns'), \
                 patch('scripts.prewarm_v5_kline.fetch_current_roster', return_value=[
                     {'code': '600000', 'name': '浦发银行', 'listed': True, 'st': False,
                      'suspended': None, 'delisting': False}]):
                prewarm_v5_universe.main()
            self.assertTrue((Path(d) / 'data' / 'cache' / 'universe_v5.db').is_file())
            self.assertTrue((Path(d) / 'data' / 'cache' / 'universe_status_v5.db').is_file())

    def test_prewarm_records_observation_after_fetch(self):
        from scripts import prewarm_v5_universe
        before = datetime(2026, 11, 16, 14, 20)
        after = before + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / 'universe.db')
            status_path = str(Path(d) / 'status.db')
            with patch('sys.argv', ['prewarm_v5_universe.py', '--db', path,
                                    '--status-db', status_path]), \
                 patch('core.trading_calendar.beijing_now', side_effect=[before, after]), \
                 patch('core.trading_calendar.is_trading_day_readonly', return_value=True), \
                 patch('core.data_engine.DataEngine', return_value=Mock()), \
                 patch('core.data_engine.close_thread_conns'), \
                 patch('scripts.prewarm_v5_kline.fetch_current_roster', return_value=[
                     {'code': '600000', 'name': '浦发银行', 'listed': True, 'st': False,
                      'suspended': None, 'delisting': False}]):
                prewarm_v5_universe.main()
            self.assertIsNone(read_universe(path, as_of=before))
            self.assertEqual(read_universe(path, as_of=after)['codes'], ['600000'])

    def test_same_day_asof_and_expiry(self):
        t = datetime(2026, 11, 16, 14, 25)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'universe.db'
            self.assertIsNone(read_universe(path, as_of=t))
            append_universe(path, ['600000', '000001'], observed_at=t, source='test')
            self.assertEqual(read_universe(path, as_of=t+timedelta(minutes=25))['codes'], ['000001', '600000'])
            self.assertIsNone(read_universe(path, as_of=t-timedelta(seconds=1)))
            self.assertIsNone(read_universe(path, as_of=t+timedelta(minutes=31)))
            self.assertIsNone(read_universe(path, as_of=t+timedelta(days=1)))
            with self.assertRaises(ValueError):
                append_universe(path, ['600000', '600000'], observed_at=t, source='test')
            with self.assertRaises(ValueError):
                append_universe(path, ['600000'], observed_at=t, source='other')
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("INSERT INTO universe_snapshot_v5 VALUES ('conflict',?,?,1)", (t.isoformat(), 'other'))
                conn.execute("INSERT INTO universe_codes_v5 VALUES ('conflict','600000')")
            with self.assertRaisesRegex(ValueError, '冲突'):
                read_universe(path, as_of=t)
