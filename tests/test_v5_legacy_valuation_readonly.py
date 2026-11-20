import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from core.legacy_valuation_readonly_v5 import valuation_as_of


class LegacyValuationTests(unittest.TestCase):
    def test_future_snapshot_excluded_and_old_source_marked_unverified(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'valuation.db'
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('create table valuation_snapshot (date,code,pe,pb,total_mv,circ_mv,fetched_at)')
                conn.executemany('insert into valuation_snapshot values (?,?,?,?,?,?,?)', [
                    ('2026-11-09','600000',1,2,3,4,'2026-11-09 15:00:00'),
                    ('2026-11-10','600000',9,2,3,4,'2026-11-10 15:00:00')])
            result = valuation_as_of(path, '600000', datetime(2026, 11, 10, 14, 50))
            self.assertEqual(result['date'], '2026-11-09')
            self.assertEqual(result['provenance'], 'legacy_unverified')
            self.assertIsNone(valuation_as_of(path, '600000', datetime(2026, 11, 9, 14, 50)))

    def test_missing_file_is_not_created(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'missing.db'
            with self.assertRaises(sqlite3.OperationalError):
                valuation_as_of(path, '600000', datetime(2026, 11, 10, 14, 50))
            self.assertFalse(path.exists())

    def test_same_second_future_fraction_is_not_available(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'valuation.db'
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('create table valuation_snapshot (date,code,pe,pb,total_mv,circ_mv,fetched_at)')
                conn.executemany('insert into valuation_snapshot values (?,?,?,?,?,?,?)', [
                    ('2026-11-09','600000',1,2,3,4,'2026-11-09 15:00:00'),
                    ('2026-11-10','600000',9,2,3,4,'2026-11-10 14:50:00.900')])
            at = datetime(2026, 11, 10, 14, 50, 0, 100000)
            self.assertEqual(valuation_as_of(path, '600000', at)['date'], '2026-11-09')
            self.assertEqual(valuation_as_of(path, '600000', at.replace(microsecond=900000))['date'],
                             '2026-11-10')
