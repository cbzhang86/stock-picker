import os
import io
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

from scripts.daily_job import job_lock


class SchedulerLockTests(unittest.TestCase):
    def test_unencodable_child_output_does_not_kill_process(self):
        from scripts import daily_job
        class AsciiConsole:
            encoding = 'ascii'
            def __init__(self):
                self.lines = []
            def write(self, text):
                text.encode('ascii')
                self.lines.append(text)
        console = AsciiConsole()
        process = MagicMock()
        process.stdout = io.StringIO('✅ valid output\n')
        process.returncode = 0
        with patch.object(daily_job, '_log_path', side_effect=OSError('no log')), \
             patch.object(daily_job.sys, 'stdout', console), \
             patch.object(daily_job.subprocess, 'Popen', return_value=process), \
             patch('threading.Timer'):
            self.assertEqual(daily_job._run('fixture.py', timeout_s=30), 0)
        self.assertIn('\\u2705', ''.join(console.lines))
        process.kill.assert_not_called()

    def test_log_failure_keeps_bounded_single_launch(self):
        from scripts import daily_job
        log = MagicMock()
        log.write.side_effect = OSError('disk full')
        process = MagicMock()
        process.stdout = io.StringIO('fixture output\n')
        process.returncode = 0
        timer = MagicMock()
        with patch.object(daily_job, '_log_path', return_value='log'), \
             patch.object(daily_job, 'open', return_value=log, create=True), \
             patch.object(daily_job.subprocess, 'Popen', return_value=process) as launch, \
             patch.object(daily_job.subprocess, 'call') as unbounded, \
             patch('threading.Timer', return_value=timer) as timer_factory:
            self.assertEqual(daily_job._run('fixture.py', timeout_s=30), 0)
            launch.assert_called_once()
            unbounded.assert_not_called()
            self.assertEqual(timer_factory.call_args.args[0], 30)
            timer.start.assert_called_once()
            timer.cancel.assert_called_once()

    def test_start_failure_never_falls_back_to_unbounded_execution(self):
        from scripts import daily_job
        with patch.object(daily_job, '_log_path', side_effect=OSError('no log')), \
             patch.object(daily_job.subprocess, 'Popen', side_effect=OSError('no process')), \
             patch.object(daily_job.subprocess, 'call') as unbounded:
            self.assertEqual(daily_job._run('fixture.py', timeout_s=30), 1)
            unbounded.assert_not_called()

    def test_log_failure_during_stream_does_not_kill_child(self):
        from scripts import daily_job
        log = MagicMock()
        log.write.side_effect = [None, OSError('disk full')]
        process = MagicMock()
        process.stdout = io.StringIO('fixture output\n')
        process.returncode = 0
        with patch.object(daily_job, '_log_path', return_value='log'), \
             patch.object(daily_job, 'open', return_value=log, create=True), \
             patch.object(daily_job.subprocess, 'Popen', return_value=process), \
             patch('threading.Timer'):
            self.assertEqual(daily_job._run('fixture.py', timeout_s=30), 0)
        process.kill.assert_not_called()
        log.close.assert_called_once()

    def test_other_process_cannot_acquire_until_release(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'job.lock')
            code = ('from scripts.daily_job import job_lock; import sys\n'
                    'with job_lock(sys.argv[1]) as acquired: print(int(acquired))')
            with job_lock(path) as acquired:
                self.assertTrue(acquired)
                out = subprocess.check_output([sys.executable, '-c', code, path], text=True)
                self.assertEqual(out.strip(), '0')
            out = subprocess.check_output([sys.executable, '-c', code, path], text=True)
            self.assertEqual(out.strip(), '1')

    def test_trading_day_eod_launches_with_normal_watchdog_even_after_close(self):
        from scripts import daily_job
        from unittest.mock import ANY
        for hour, minute in ((15, 11), (14, 55), (11, 29)):
            with self.subTest(hour=hour, minute=minute), \
                 patch.object(daily_job, '_beijing_now', return_value=datetime(2026, 11, 10, hour, minute)), \
                 patch('core.trading_calendar.is_trading_day_readonly', return_value=True), \
                 patch.object(daily_job, '_precheck_quota'), \
                 patch.object(daily_job, '_ensure_universe_snapshot', return_value=True), \
                 patch.object(daily_job, '_run', return_value=0) as run:
                # A child exit code of zero alone is insufficient for delivery.
                self.assertEqual(daily_job._run_eod(), 1)
                run.assert_called_once_with('eod_stock_picker.py', ['--mode', 'short'],
                                            output_sink=ANY, extra_env=ANY)

    def test_trading_day_auto_does_not_run_maintenance(self):
        from scripts import daily_job
        with patch.object(sys, 'argv', ['daily_job.py']), \
             patch.dict(os.environ, {'ASHAREHUB_API_KEY': 'test'}), \
             patch('core.trading_calendar.beijing_now', return_value=datetime(2026, 11, 10, 14, 50)), \
             patch('core.trading_calendar.is_trading_day_readonly', return_value=True), \
             patch.object(daily_job, '_prune_logs'), \
             patch.object(daily_job, '_run_eod', return_value=0) as eod, \
             patch.object(daily_job, '_run') as run:
            self.assertEqual(daily_job.main(), 0)
            # 交易日的自动调度走短线链路（正式推荐、predictions 落库、drift 采样都在 eod 里）。
            eod.assert_called_once()
            run.assert_not_called()

    def test_maintenance_rejected_before_close(self):
        from scripts import daily_job
        with patch.object(sys, 'argv', ['daily_job.py', '--time-mode', 'maintenance']), \
             patch.dict(os.environ, {'ASHAREHUB_API_KEY': 'test'}), \
             patch('core.trading_calendar.beijing_now', return_value=datetime(2026, 11, 10, 14, 50)), \
             patch.object(daily_job, '_prune_logs'), patch.object(daily_job, '_run') as run:
            self.assertEqual(daily_job.main(), 1)
            run.assert_not_called()
