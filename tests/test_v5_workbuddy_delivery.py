import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from scripts.audit_v5_workbuddy_delivery import BEIJING, audit_workbuddy


class WorkBuddyDeliveryTests(unittest.TestCase):
    def test_host_success_keeps_previous_day_reference_and_delivery_distinct(self):
        target_day = date(2026, 11, 20)
        started = int(datetime(2026, 11, 20, 17, tzinfo=BEIJING).timestamp() * 1000)
        raw = json.dumps([{'artifacts': ['data/reports/short_20261119_briefing.md'],
                           'output': 'short_20261119_briefing.md', 'runResult': 'short_20261118_briefing.md'}])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'host.db'
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.executescript('''CREATE TABLE automations(id,name,status,next_run_at);
                    CREATE TABLE automation_runs(thread_id,automation_id,created_at,updated_at,result_success,
                                                failure_code,metadata_json,runs_json);
                    CREATE TABLE automation_delivery_outbox(automation_id,run_id,status,payload_json,finished_at,last_error_code);''')
                conn.execute('INSERT INTO automations VALUES (?,?,?,?)', ('my-task', 'fixture', 'ACTIVE', started))
                conn.executemany('INSERT INTO automation_runs VALUES (?,?,?,?,?,?,?,?)', [
                    ('run', 'my-task', started, started + 100, 1, None, '{"runKind":"missed"}', raw),
                    ('other', 'other-task', started, started + 200, 1, None, '{}', raw)])
                conn.execute('INSERT INTO automation_delivery_outbox VALUES (?,?,?,?,?,?)',
                             ('my-task', 'run', 'succeeded', '{"file":"short_20261119_briefing.md"}', started+500, None))
            before = path.read_bytes()
            report = audit_workbuddy(path, 'my-task', target_day, target_day)
            self.assertEqual(path.read_bytes(), before)
            run, = report['runs']
            self.assertTrue(run['reported_success'])
            self.assertEqual(run['previous_day_briefing_references'], ['short_20261119_briefing.md'])
            self.assertEqual(run['current_day_selected_briefings'], [])
            self.assertEqual(run['delivery_records'][0]['host_status'], 'succeeded')
            self.assertEqual(run['run_recorded_at'], '2026-11-20T17:00:00+08:00')
