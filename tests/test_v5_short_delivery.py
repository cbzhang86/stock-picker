import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from reports.short_delivery import CHILD_RESULT_PREFIX, HOST_BRIEFING_PREFIX, read_current_briefing
from scripts import daily_job


class ShortDeliveryTests(unittest.TestCase):
    def test_missed_prior_session_is_not_run_under_the_current_date(self):
        console = io.StringIO()
        with patch.object(sys, 'argv', ['daily_job.py', '--host-briefing', '--scheduled-date', '2026-11-19']), \
             patch.object(daily_job, '_beijing_now', return_value=datetime(2026, 11, 20, 14, 50)), \
             patch.object(daily_job, '_prune_logs') as prune, patch.object(daily_job, '_run') as run, \
             redirect_stdout(console):
            self.assertEqual(daily_job.main(), 0)
        prune.assert_not_called()
        run.assert_not_called()
        result = json.loads(console.getvalue()[len(HOST_BRIEFING_PREFIX):])
        self.assertEqual(result['reason'], 'scheduled_date_mismatch')
        self.assertEqual(result['status'], 'no_new_report')
        self.assertIsNone(result['briefing_path'])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.directory = self.root / 'data' / 'reports'
        self.directory.mkdir(parents=True)
        self.started = datetime(2026, 11, 20, 15, 10)
        self.finished = self.started + timedelta(seconds=10)
        # _run_eod 在跑子进程前会先确认当日股票池快照可用（否则正式推荐必被
        # provenance 熔断），这里只测交付校验，快照与配额一律按"已满足"打桩。
        fresh_universe = patch.object(daily_job, '_ensure_universe_snapshot', return_value=True)
        fresh_universe.start()
        self.addCleanup(fresh_universe.stop)

    def record(self, name, at=None, status='reference', cutoff=None):
        content = '# 本次简报\n'
        path = self.directory / name
        path.write_bytes(content.encode('utf-8'))
        complete = at or self.finished
        return {'version': 1, 'status': status, 'date': complete.date().isoformat(),
                'completed_at_beijing': complete.isoformat(), 'quote_cutoff': cutoff,
                'briefing_path': str(path), 'briefing_sha256': hashlib.sha256(path.read_bytes()).hexdigest()}

    def test_rejects_previous_day_previous_attempt_and_modified_contents(self):
        current = self.record('short_20261120_attempt_151005000000_briefing.md')
        past_attempt = self.record('short_20261120_attempt_150005000000_briefing.md')
        prev_day = self.record('short_20261119_attempt_151005000000_briefing.md', self.finished - timedelta(days=1))
        options = {'started_at': self.started, 'finished_at': self.finished}
        for payload in ([], [current, current], [past_attempt], [prev_day]):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                read_current_briefing(list(map(json.dumps, payload)), self.directory, **options)
        result = read_current_briefing([json.dumps(current)], self.directory, **options)
        self.assertEqual(result['briefing_text'], '# 本次简报\n')
        Path(current['briefing_path']).write_text('modified', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '摘要'):
            read_current_briefing([json.dumps(current)], self.directory, **options)

    def test_expired_formal_is_replaced_by_new_reference_in_host_mode(self):
        self.started = datetime(2026, 11, 20, 14, 55)
        self.finished = datetime(2026, 11, 20, 14, 57)
        formal = self.record('short_20261120_briefing.md', datetime(2026, 11, 20, 14, 56, 59),
                             'formal', '20261120145600')
        mock_process = MagicMock(stdout=io.StringIO('历史文件 short_20261119_briefing.md\n' +
                                                   CHILD_RESULT_PREFIX + json.dumps(formal) + '\n'), returncode=0)
        console = io.StringIO()
        with patch.object(daily_job, 'PROJECT_ROOT', str(self.root)), \
             patch.object(daily_job, 'LOG_DIR', str(self.root / 'logs')), \
             patch.object(daily_job, '_log_path', return_value=None), patch.object(daily_job, '_precheck_quota'), \
             patch.object(daily_job, '_beijing_now', side_effect=[self.started, self.finished]), \
             patch.object(daily_job.subprocess, 'Popen', return_value=mock_process), patch('threading.Timer'), \
             patch('core.trading_calendar.is_trading_day_readonly', return_value=True), redirect_stdout(console):
            self.assertEqual(daily_job._run_eod(host_briefing=True), 0)
        line = console.getvalue().strip()
        self.assertTrue(line.startswith(HOST_BRIEFING_PREFIX))
        self.assertNotIn('short_20261119_briefing.md', line)
        result = json.loads(line[len(HOST_BRIEFING_PREFIX):])
        self.assertEqual(result['status'], 'reference')
        self.assertNotEqual(result['briefing_path'], formal['briefing_path'])
        self.assertIn('交付前已过有效期', result['briefing_text'])
        self.assertEqual(Path(formal['briefing_path']).read_text(encoding='utf-8'), '# 本次简报\n')

    def test_default_eod_validates_child_result_and_records_local_only_handoff(self):
        reference = self.record('short_20261120_attempt_151005000000_briefing.md')
        log_dir = self.root / 'logs'
        console = io.StringIO()

        def child(script, args, *, output_sink, extra_env=None):
            output_sink('误引旧文件 short_20261119_briefing.md\n')
            output_sink(CHILD_RESULT_PREFIX + json.dumps(reference) + '\n')
            return 0

        with patch.object(daily_job, 'PROJECT_ROOT', str(self.root)), patch.object(daily_job, 'LOG_DIR', str(log_dir)), \
             patch.object(daily_job, '_precheck_quota'), patch.object(daily_job, '_run', side_effect=child), \
             patch.object(daily_job, '_beijing_now', side_effect=[self.started, self.finished]), \
             patch('core.trading_calendar.is_trading_day_readonly', return_value=True), redirect_stdout(console):
            self.assertEqual(daily_job._run_eod(), 0)
        text = console.getvalue()
        self.assertNotIn('short_20261119', text)
        self.assertTrue(text.startswith('# 本次简报\n'))
        local = (log_dir / 'daily_job_20261120.log').read_text(encoding='utf-8')
        receipt = json.loads(local.removeprefix('V5_LOCAL_HANDOFF '))
        self.assertNotIn('briefing_text', receipt)
        self.assertEqual(receipt['briefing_sha256'], reference['briefing_sha256'])
        self.assertEqual(receipt['status'], 'reference')

    def test_formal_quote_expiry_can_be_earlier_than_auction(self):
        start = datetime(2026, 11, 20, 14, 50)
        formal = self.record('short_20261120_briefing.md', start+timedelta(seconds=20), 'formal', '20261120144900')
        before = read_current_briefing([json.dumps(formal)], self.directory, started_at=start,
                                       finished_at=start+timedelta(seconds=59))
        self.assertEqual(before['valid_until_beijing'], '2026-11-20T14:51:00')
        at_expiry = read_current_briefing([json.dumps(formal)], self.directory, started_at=start,
                                          finished_at=start+timedelta(minutes=1))
        self.assertEqual(at_expiry['status'], 'formal_expired')
        self.assertIsNone(at_expiry['briefing_path'])

    def test_formal_expires_while_parent_reads_and_hashes_file(self):
        start = datetime(2026, 11, 20, 14, 50)
        finish = start + timedelta(seconds=25)
        at_expiry = start + timedelta(minutes=1)
        formal = self.record('short_20261120_briefing.md', start + timedelta(seconds=20), 'formal', '20261120144900')
        process = MagicMock(stdout=io.StringIO(CHILD_RESULT_PREFIX + json.dumps(formal) + '\n'), returncode=0)
        console = io.StringIO()
        with patch.object(daily_job, 'PROJECT_ROOT', str(self.root)), \
             patch.object(daily_job, 'LOG_DIR', str(self.root / 'logs')), \
             patch.object(daily_job, '_log_path', return_value=None), patch.object(daily_job, '_precheck_quota'), \
             patch.object(daily_job, '_beijing_now', side_effect=[start, finish, at_expiry]), \
             patch.object(daily_job.subprocess, 'Popen', return_value=process), patch('threading.Timer'), \
             patch('core.trading_calendar.is_trading_day_readonly', return_value=True), redirect_stdout(console):
            self.assertEqual(daily_job._run_eod(host_briefing=True), 0)
        result = json.loads(console.getvalue().removeprefix(HOST_BRIEFING_PREFIX))
        self.assertEqual(result['status'], 'reference')
        self.assertIsNone(result['valid_until_beijing'])
        self.assertNotIn('# 本次简报', result['briefing_text'])

    def test_same_day_artifact_outside_output_folder_is_rejected(self):
        record = self.record('short_20261120_attempt_151005000000_briefing.md')
        path = Path(record['briefing_path'])
        other = self.root / path.name
        other.write_bytes(path.read_bytes())
        with self.assertRaisesRegex(ValueError, '输出目录'):
            read_current_briefing([json.dumps({**record, 'briefing_path': str(other)})], self.directory,
                                  started_at=self.started, finished_at=self.finished)

    def test_no_new_report_and_failed_process_never_reuse_an_old_file(self):
        previous = self.record('short_20261119_briefing.md', self.finished - timedelta(days=1), 'formal')
        record = {'version': 1, 'status': 'no_new_report', 'date': self.finished.date().isoformat(),
                  'completed_at_beijing': self.finished.isoformat()}
        options = {'started_at': self.started, 'finished_at': self.finished}
        result = read_current_briefing([json.dumps(record)], self.directory, **options)
        self.assertIsNone(result['briefing_path'])
        with self.assertRaisesRegex(ValueError, '不得引用'):
            read_current_briefing([json.dumps({**record, 'briefing_path': previous['briefing_path']})],
                                  self.directory, **options)
        console = io.StringIO()
        with patch.object(daily_job, '_precheck_quota'), patch.object(daily_job, '_beijing_now', return_value=self.started), \
             patch.object(daily_job, '_run', return_value=17), \
             patch('core.trading_calendar.is_trading_day_readonly', return_value=True), redirect_stdout(console):
            self.assertEqual(daily_job._run_eod(host_briefing=True), 17)
        self.assertEqual(console.getvalue(), '')
