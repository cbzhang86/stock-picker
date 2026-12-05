import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from core.exchange_status_v5 import exchange_exclusions_as_of
from core.pit_universe import status_coverage_as_of
from core.pit_universe_store import (append_observed_statuses, append_status,
                                     eligible_universe_as_of, known_status_as_of)


class UniverseStoreTests(unittest.TestCase):
    def test_complete_observation_preserves_names_and_does_not_invent_effective_dates(self):
        observed = datetime(2026, 12, 4, 14, 28)
        rows = [
            {'code': '600000', 'name': '浦发银行', 'listed': True, 'st': False,
             'suspended': None, 'delisting': False},
            {'code': '600001', 'name': '*ST示例', 'listed': True, 'st': True,
             'suspended': None, 'delisting': False},
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'status.db'
            snapshot = append_observed_statuses(
                path, rows, observed_at=observed, source='fixture')
            frame = known_status_as_of(path, observed)
            self.assertEqual(set(frame['raw_name']), {'浦发银行', '*ST示例'})
            self.assertEqual(set(frame['snapshot_id']), {snapshot})
            self.assertEqual(set(frame['effective_at']), {observed.isoformat()})
            self.assertEqual(eligible_universe_as_of(path, observed)['code'].tolist(),
                             ['600000'])
            with self.assertRaises(sqlite3.IntegrityError):
                append_observed_statuses(path, rows, observed_at=observed,
                                         source='fixture')

    def test_exchange_exclusion_overlays_provider_until_clear_is_effective_and_public(self):
        decision = datetime(2026, 6, 2, 14, 50)
        start = {'code': 'sh.688287', 'restriction': 'st', 'active': True, 'effective_date': '2026-06-02',
                 'published_date': '2026-06-01', 'source': 'fixture announcement'}
        suspend = {**start, 'restriction': 'suspended', 'effective_date': '2026-06-03'}
        clear = {**start, 'active': False, 'effective_date': '2026-06-02', 'published_date': '2026-06-02'}
        events = [clear, start, suspend]
        self.assertEqual(exchange_exclusions_as_of(events, decision),
                         [{**start, 'known_by': '2026-06-02T00:00:00'}])
        self.assertEqual(exchange_exclusions_as_of(events, decision + timedelta(days=1)),
                         [{**suspend, 'known_by': '2026-06-02T00:00:00'}])
        with self.assertRaisesRegex(ValueError, '重复'):
            exchange_exclusions_as_of([start, {**start, 'active': False}], decision)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'status.db'
            append_status(path, code='688287', effective_at=decision, available_at=decision, listed=True,
                          st=False, suspended=False, delisting=False, source='fixture provider')
            self.assertEqual(eligible_universe_as_of(path, decision, require_execution_status=True)['code'].tolist(),
                             ['688287'])
            self.assertTrue(eligible_universe_as_of(path, decision, require_execution_status=True,
                                                   exchange_events=events).empty)

    def test_effective_and_available_times_both_control_universe(self):
        t = datetime(2026, 11, 10, 14, 50)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'status.db'
            append_status(path, code='600000', effective_at=t-timedelta(days=1),
                          available_at=t-timedelta(days=1), listed=True, st=False, source='test')
            append_status(path, code='600000', effective_at=t-timedelta(hours=1),
                          available_at=t+timedelta(minutes=1), listed=True, st=True, source='test')
            append_status(path, code='000001', effective_at=t-timedelta(days=1),
                          available_at=t-timedelta(days=1), listed=True, st=None, source='test')
            self.assertEqual(eligible_universe_as_of(path, t)['code'].tolist(), ['600000'])
            self.assertTrue(eligible_universe_as_of(path, t+timedelta(minutes=1)).empty)
            with self.assertRaises(sqlite3.IntegrityError):
                append_status(path, code='600000', effective_at=t-timedelta(days=1),
                              available_at=t-timedelta(days=1), listed=False, st=False, source='other')

    def test_read_missing_store_does_not_create_it(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'missing.db'
            with self.assertRaises(sqlite3.OperationalError):
                eligible_universe_as_of(path, datetime(2026, 11, 10, 14, 50))
            self.assertFalse(path.exists())

    def test_legacy_flags_remain_unknown_and_dated_suspension_and_delisting_are_excluded(self):
        day = datetime(2026, 6, 2, 14, 50)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'status.db'
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('''CREATE TABLE universe_events_v5 (
                    code TEXT, effective_at TEXT, available_at TEXT, listed INTEGER, st INTEGER, source TEXT,
                    PRIMARY KEY(code,effective_at,available_at))''')
                conn.execute('INSERT INTO universe_events_v5 VALUES (?,?,?,?,?,?)',
                             ('000001', day.isoformat(), day.isoformat(), 1, 0, 'legacy'))
            self.assertEqual(eligible_universe_as_of(path, day)['code'].tolist(), ['000001'])
            self.assertTrue(eligible_universe_as_of(path, day, require_execution_status=True).empty)
            opening = day.replace(hour=9, minute=30)
            for code, suspended, delisting in (('002200', True, False), ('300698', False, True)):
                append_status(path, code=code, effective_at=opening, available_at=opening, source='synthetic',
                              listed=True, st=False, suspended=suspended, delisting=delisting)
            resume = opening + timedelta(days=1)
            append_status(path, code='002200', effective_at=resume, available_at=opening, source='synthetic',
                          listed=True, st=False, suspended=False, delisting=False)
            observed = status_coverage_as_of(known_status_as_of(path, day), day,
                expected_codes=['000001', '002200', '300698'], expected_source='fixture roster',
                expected_available_at=opening, require_execution_status=True)
            self.assertEqual(observed['known_count'], 2)
            self.assertEqual(observed['eligible_count'], 0)
            self.assertEqual(observed['unknown_codes'], ['000001'])
            after = eligible_universe_as_of(path, resume, require_execution_status=True)
            self.assertEqual(after['code'].tolist(), ['002200'])
