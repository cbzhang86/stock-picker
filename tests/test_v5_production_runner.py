import hashlib
import json
import tempfile
import unittest
import subprocess
from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.model_challengers_v5 import challenger_artifact_hash
from core.scheduler_receipts_v5 import load_receipts, successful_receipt, write_receipt
from reports.short_delivery import HOST_BRIEFING_PREFIX
from scripts.audit_v5_scheduler_receipts import audit_receipts
from scripts.run_v5_production import run_production
from scripts.run_v5_scheduler_daemon import (acceptance_snapshot_needed, daemon_tick,
                                             calendar_refresh_decision,
                                             kline_prewarm_decision, prewarm_decision,
                                             scheduler_decision,
                                             write_acceptance_snapshot)
from scripts.eod_stock_picker import _collect_reference_quotes, _persist_scheduler_snapshot


class ProductionRunnerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'data' / 'cache').mkdir(parents=True)
        (self.root / 'scripts').mkdir()
        (self.root / 'scripts' / 'daily_job.py').write_text('', encoding='utf-8')
        self.receipts = self.root / 'receipts'
        self.logs = self.root / 'logs'

    def _briefing(self, day='2026-12-02'):
        path = self.root / f'short_{day.replace("-", "")}_attempt_145100000000_briefing.md'
        path.write_text('# reference\n', encoding='utf-8')
        return path, hashlib.sha256(path.read_bytes()).hexdigest()

    def test_before_window_runs_and_returns_reference_briefing(self):
        path, digest = self._briefing()
        payload = {'version': 1, 'status': 'reference', 'briefing_path': str(path),
                   'briefing_sha256': digest}
        proc = MagicMock(returncode=0, stdout=HOST_BRIEFING_PREFIX + json.dumps(payload) + '\n', stderr='')
        times = iter([datetime(2026, 12, 2, 9, 15), datetime(2026, 12, 2, 9, 16)])
        with patch('core.trading_calendar.is_trading_day_readonly', return_value=True), \
             patch('scripts.run_v5_production.subprocess.run', return_value=proc) as child:
            code, row = run_production(root=self.root, receipts_dir=self.receipts, logs_dir=self.logs,
                                       now_fn=lambda: next(times))
        self.assertEqual(code, 0)
        self.assertEqual(row['outcome'], 'pre_schedule_briefing_ready')
        self.assertEqual(row['host_status'], 'reference')
        child.assert_called_once()
        stored, errors = load_receipts(self.receipts)
        self.assertFalse(errors)
        self.assertEqual(stored[0]['outcome'], 'pre_schedule_briefing_ready')
        self.assertIsNone(successful_receipt(self.receipts, date(2026, 12, 2)))

    def test_frozen_challenger_is_passed_to_child_only_when_present(self):
        artifact = self.root / 'references' / 'v5_elastic_net_proxy_artifact_20261204.json'
        artifact.parent.mkdir()
        artifact.write_text('{}', encoding='utf-8')
        path, digest = self._briefing()
        payload = {'version': 1, 'status': 'reference', 'briefing_path': str(path),
                   'briefing_sha256': digest}
        proc = MagicMock(returncode=0,
                         stdout=HOST_BRIEFING_PREFIX + json.dumps(payload) + '\n', stderr='')
        times = iter([datetime(2026, 12, 2, 9, 15), datetime(2026, 12, 2, 9, 16)])
        with patch('core.trading_calendar.is_trading_day_readonly', return_value=True), \
             patch('scripts.run_v5_production.subprocess.run', return_value=proc) as child:
            code, _ = run_production(root=self.root, receipts_dir=self.receipts,
                                     logs_dir=self.logs, now_fn=lambda: next(times))
        self.assertEqual(code, 0)
        self.assertEqual(child.call_args.kwargs['env']['V5_MODEL_CHALLENGER_ARTIFACT'],
                         str(artifact))

    def test_pre_schedule_briefings_do_not_consume_daemon_attempts(self):
        for index in range(3):
            write_receipt(self.receipts, {
                'version': 1, 'run_id': f'10000000-0000-0000-0000-00000000000{index}',
                'scheduled_date': '2026-12-02', 'phase': 'finished',
                'outcome': 'pre_schedule_briefing_ready', 'exit_code': 0,
                'started_at_beijing': f'2026-12-02T{9 + index:02d}:00:00',
                'finished_at_beijing': f'2026-12-02T{9 + index:02d}:00:10',
                'host_status': 'reference', 'briefing_path': None,
                'briefing_sha256': None,
            })
        self.assertEqual(scheduler_decision(datetime(2026, 12, 2, 14, 50), self.receipts),
                         ('run', 1))

    def test_late_reference_is_success_and_duplicate_is_suppressed(self):
        path, digest = self._briefing()
        payload = {'version': 1, 'status': 'reference', 'briefing_path': str(path),
                   'briefing_sha256': digest}
        proc = MagicMock(returncode=0, stdout=HOST_BRIEFING_PREFIX + json.dumps(payload) + '\n', stderr='')
        times = iter([datetime(2026, 12, 2, 15, 10), datetime(2026, 12, 2, 15, 11),
                      datetime(2026, 12, 2, 15, 12), datetime(2026, 12, 2, 15, 13)])
        with patch('core.trading_calendar.is_trading_day_readonly', return_value=True), \
             patch('scripts.run_v5_production.subprocess.run', return_value=proc) as child:
            first_code, first = run_production(root=self.root, receipts_dir=self.receipts, logs_dir=self.logs,
                                                now_fn=lambda: next(times))
            second_code, second = run_production(root=self.root, receipts_dir=self.receipts, logs_dir=self.logs,
                                                  now_fn=lambda: next(times))
        self.assertEqual((first_code, first['outcome']), (0, 'briefing_ready'))
        self.assertEqual((second_code, second['outcome']), (0, 'duplicate_suppressed'))
        self.assertEqual(child.call_count, 1)
        self.assertEqual(successful_receipt(self.receipts, date(2026, 12, 2))['run_id'], first['run_id'])

    def test_stale_complete_calendar_still_allows_reference_briefing(self):
        path, digest = self._briefing()
        payload = {'version': 1, 'status': 'reference', 'briefing_path': str(path),
                   'briefing_sha256': digest}
        proc = MagicMock(returncode=0,
                         stdout=HOST_BRIEFING_PREFIX + json.dumps(payload) + '\n', stderr='')
        times = iter([datetime(2026, 12, 2, 14, 50), datetime(2026, 12, 2, 14, 51)])
        with patch('core.trading_calendar.is_trading_day_readonly', return_value=None), \
             patch('core.trading_calendar.cached_trading_day_hint', return_value=True), \
             patch('scripts.run_v5_production.subprocess.run', return_value=proc) as child:
            code, row = run_production(root=self.root, receipts_dir=self.receipts,
                                       logs_dir=self.logs, now_fn=lambda: next(times))
        self.assertEqual((code, row['outcome'], row['host_status']),
                         (0, 'briefing_ready', 'reference'))
        self.assertEqual(row['reason'], 'stale_calendar_reference_only')
        child.assert_called_once()

    def test_stale_calendar_reference_fallback_rejects_formal_payload(self):
        path, digest = self._briefing()
        payload = {'version': 1, 'status': 'formal', 'briefing_path': str(path),
                   'briefing_sha256': digest}
        proc = MagicMock(returncode=0,
                         stdout=HOST_BRIEFING_PREFIX + json.dumps(payload) + '\n', stderr='')
        times = iter([datetime(2026, 12, 2, 14, 50), datetime(2026, 12, 2, 14, 51)])
        with patch('core.trading_calendar.is_trading_day_readonly', return_value=None), \
             patch('core.trading_calendar.cached_trading_day_hint', return_value=True), \
             patch('scripts.run_v5_production.subprocess.run', return_value=proc):
            code, row = run_production(root=self.root, receipts_dir=self.receipts,
                                       logs_dir=self.logs, now_fn=lambda: next(times))
        self.assertEqual((code, row['outcome']), (1, 'failed'))
        self.assertIn('只能生成参考简报', row['reason'])

    def test_unknown_calendar_without_complete_hint_still_fails_closed(self):
        child = MagicMock()
        times = iter([datetime(2026, 12, 2, 14, 50), datetime(2026, 12, 2, 14, 51)])
        with patch('core.trading_calendar.is_trading_day_readonly', return_value=None), \
             patch('core.trading_calendar.cached_trading_day_hint', return_value=None), \
             patch('scripts.run_v5_production.subprocess.run', child):
            code, row = run_production(root=self.root, receipts_dir=self.receipts,
                                       logs_dir=self.logs, now_fn=lambda: next(times))
        self.assertEqual((code, row['outcome'], row['reason']),
                         (3, 'calendar_unknown', 'trading_calendar_unavailable'))
        child.assert_not_called()

    def test_failed_child_does_not_block_retry(self):
        failed = MagicMock(returncode=17, stdout='', stderr='failed')
        path, digest = self._briefing()
        success = MagicMock(returncode=0, stderr='', stdout=HOST_BRIEFING_PREFIX + json.dumps(
            {'version': 1, 'status': 'reference', 'briefing_path': str(path), 'briefing_sha256': digest}) + '\n')
        times = iter([datetime(2026, 12, 2, 14, 50), datetime(2026, 12, 2, 14, 51),
                      datetime(2026, 12, 2, 14, 52), datetime(2026, 12, 2, 14, 53)])
        with patch('core.trading_calendar.is_trading_day_readonly', return_value=True), \
             patch('scripts.run_v5_production.subprocess.run', side_effect=[failed, success]):
            first = run_production(root=self.root, receipts_dir=self.receipts, logs_dir=self.logs,
                                   now_fn=lambda: next(times))
            second = run_production(root=self.root, receipts_dir=self.receipts, logs_dir=self.logs,
                                    now_fn=lambda: next(times))
        self.assertEqual(first[0], 1)
        self.assertEqual(second[0], 0)

    def test_timeout_preserves_partial_child_output(self):
        times = iter([datetime(2026, 12, 2, 14, 50), datetime(2026, 12, 2, 14, 51)])
        timeout = subprocess.TimeoutExpired(['fixture'], 1, output=b'partial stdout',
                                            stderr=b'partial stderr')
        with patch('core.trading_calendar.is_trading_day_readonly', return_value=True), \
             patch('scripts.run_v5_production.subprocess.run', side_effect=timeout):
            code, row = run_production(root=self.root, receipts_dir=self.receipts,
                                       logs_dir=self.logs, timeout_seconds=1,
                                       now_fn=lambda: next(times))
        self.assertEqual((code, row['outcome']), (124, 'timeout'))
        log = Path(row['log_path']).read_text(encoding='utf-8')
        self.assertIn('partial stdout', log)
        self.assertIn('partial stderr', log)

    def test_coverage_allows_late_but_requires_artifacts_and_minimum_days(self):
        path, digest = self._briefing()
        rows = []
        for index, day in enumerate(('2026-12-01', '2026-12-02')):
            rows.append({'version': 1, 'run_id': f'00000000-0000-0000-0000-00000000000{index}',
                         'scheduled_date': day, 'phase': 'finished', 'outcome': 'briefing_ready',
                         'started_at_beijing': day + ('T15:10:00' if index == 0 else 'T14:50:00'),
                         'finished_at_beijing': day + 'T15:11:00', 'exit_code': 0,
                         'briefing_path': str(path), 'briefing_sha256': digest, 'host_status': 'reference'})
        from core.scheduler_receipts_v5 import write_receipt
        for row in rows:
            write_receipt(self.receipts, row)
        report = audit_receipts(self.receipts, date(2026, 12, 1), date(2026, 12, 2),
                                min_trading_days=2, trading_day_fn=lambda _: True)
        self.assertTrue(report['coverage_passed'])
        self.assertEqual(report['late_but_available'], ['2026-12-01'])

    def test_failed_on_time_attempt_does_not_make_late_success_on_time(self):
        path, digest = self._briefing()
        from core.scheduler_receipts_v5 import write_receipt
        common = {'version': 1, 'scheduled_date': '2026-12-02', 'phase': 'finished'}
        write_receipt(self.receipts, {**common,
            'run_id': '20000000-0000-0000-0000-000000000001', 'outcome': 'failed',
            'started_at_beijing': '2026-12-02T14:50:00',
            'finished_at_beijing': '2026-12-02T14:51:00', 'exit_code': 1})
        write_receipt(self.receipts, {**common,
            'run_id': '20000000-0000-0000-0000-000000000002', 'outcome': 'briefing_ready',
            'started_at_beijing': '2026-12-02T15:10:00',
            'finished_at_beijing': '2026-12-02T15:11:00', 'exit_code': 0,
            'briefing_path': str(path), 'briefing_sha256': digest, 'host_status': 'reference'})
        report = audit_receipts(self.receipts, date(2026, 12, 2), date(2026, 12, 2),
                                min_trading_days=1, trading_day_fn=lambda _: True)
        self.assertEqual(report['late_but_available'], ['2026-12-02'])

    def test_daemon_waits_until_1450_and_limits_retries(self):
        self.assertEqual(scheduler_decision(datetime(2026, 12, 2, 14, 49), self.receipts)[0],
                         'wait_for_window')
        from core.scheduler_receipts_v5 import write_receipt
        for index, minute in enumerate((50, 53, 56)):
            write_receipt(self.receipts, {
                'version': 1, 'run_id': f'10000000-0000-0000-0000-00000000000{index}',
                'scheduled_date': '2026-12-02', 'phase': 'finished', 'outcome': 'failed',
                'started_at_beijing': f'2026-12-02T14:{minute:02d}:00',
                'finished_at_beijing': f'2026-12-02T14:{minute:02d}:30', 'exit_code': 1})
        action, attempts = scheduler_decision(datetime(2026, 12, 2, 15, 0), self.receipts)
        self.assertEqual((action, attempts), ('attempts_exhausted', 3))

    def test_daemon_prewarms_once_before_tail_window_without_consuming_run(self):
        state = self.root / 'prewarm.json'
        observed = {'snapshot_id': 'fresh-universe'}
        universes = iter([None, observed])
        prewarm = MagicMock(return_value=0)
        action, detail = daemon_tick(
            datetime(2026, 12, 2, 14, 25), root=self.root,
            receipts_dir=self.receipts, logs_dir=self.logs, prewarm_state=state,
            prewarm_fn=prewarm, universe_fn=lambda *_: next(universes),
            trading_day_fn=lambda _: True,
            now_fn=lambda: datetime(2026, 12, 2, 14, 25, 5))
        self.assertEqual(action, 'prewarm')
        self.assertTrue(detail['success'])
        self.assertEqual(detail['snapshot_id'], 'fresh-universe')
        prewarm.assert_called_once()
        self.assertIsNone(successful_receipt(self.receipts, date(2026, 12, 2)))
        self.assertEqual(scheduler_decision(datetime(2026, 12, 2, 14, 50), self.receipts),
                         ('run', 1))

    def test_unknown_calendar_refreshes_once_before_prewarm(self):
        state = self.root / 'calendar-refresh.json'
        refresh = MagicMock(return_value={'updated': '2027-01-04', 'target_year_days': 242})
        action, detail = daemon_tick(
            datetime(2027, 1, 4, 14, 15), root=self.root,
            receipts_dir=self.receipts, logs_dir=self.logs,
            calendar_refresh_state=state, calendar_refresh_fn=refresh,
            trading_day_fn=lambda _: None,
            now_fn=lambda: datetime(2027, 1, 4, 14, 15, 5))
        self.assertEqual(action, 'calendar_refresh')
        self.assertTrue(detail['success'])
        refresh.assert_called_once()
        next_action, saved = calendar_refresh_decision(
            datetime(2027, 1, 4, 14, 16), state_path=state,
            trading_day_fn=lambda _: None)
        self.assertEqual(next_action, 'calendar_refresh_attempted')
        self.assertTrue(saved['success'])

    def test_failed_calendar_refresh_has_bounded_delayed_retry(self):
        state = self.root / 'calendar-refresh.json'
        refresh = MagicMock(side_effect=RuntimeError('offline'))
        action, detail = daemon_tick(
            datetime(2027, 1, 4, 14, 15), root=self.root,
            receipts_dir=self.receipts, logs_dir=self.logs,
            calendar_refresh_state=state, calendar_refresh_fn=refresh,
            trading_day_fn=lambda _: None,
            now_fn=lambda: datetime(2027, 1, 4, 14, 15, 5))
        self.assertEqual(action, 'calendar_refresh')
        self.assertFalse(detail['success'])
        self.assertIn('offline', detail['reason'])
        self.assertEqual(calendar_refresh_decision(
            datetime(2027, 1, 4, 14, 16), state_path=state,
            trading_day_fn=lambda _: None)[0], 'calendar_refresh_retry_wait')
        second_action, second_detail = daemon_tick(
            datetime(2027, 1, 4, 14, 17, 6), root=self.root,
            receipts_dir=self.receipts, logs_dir=self.logs,
            calendar_refresh_state=state, calendar_refresh_fn=refresh,
            trading_day_fn=lambda _: None,
            now_fn=lambda: datetime(2027, 1, 4, 14, 17, 10))
        self.assertEqual(second_action, 'calendar_refresh')
        self.assertEqual(second_detail['attempts'], 2)
        self.assertEqual(calendar_refresh_decision(
            datetime(2027, 1, 4, 14, 18), state_path=state,
            trading_day_fn=lambda _: None)[0], 'calendar_refresh_attempted')
        self.assertEqual(refresh.call_count, 2)

    def test_december_proactively_refreshes_unknown_next_year(self):
        state = self.root / 'calendar-refresh.json'
        refresh = MagicMock(return_value={'updated': '2026-12-16',
                                          'target_year_days': 242})

        def coverage(day):
            return True if day.year == 2026 else None

        action, detail = daemon_tick(
            datetime(2026, 12, 16, 14, 15), root=self.root,
            receipts_dir=self.receipts, logs_dir=self.logs,
            calendar_refresh_state=state, calendar_refresh_fn=refresh,
            trading_day_fn=coverage,
            now_fn=lambda: datetime(2026, 12, 16, 14, 15, 5))
        self.assertEqual(action, 'calendar_refresh')
        self.assertTrue(detail['success'])
        refresh.assert_called_once()

    def test_known_calendar_does_not_schedule_refresh(self):
        self.assertEqual(calendar_refresh_decision(
            datetime(2026, 12, 4, 14, 15), state_path=self.root / 'unused.json',
            trading_day_fn=lambda _: True), (None, None))

    def test_calendar_refresh_subprocess_timeout_is_bounded_and_recorded(self):
        state = self.root / 'calendar-refresh.json'
        with patch('scripts.run_v5_scheduler_daemon.subprocess.run',
                   side_effect=subprocess.TimeoutExpired(['refresh'], 90)) as child:
            action, detail = daemon_tick(
                datetime(2027, 1, 4, 14, 15), root=self.root,
                receipts_dir=self.receipts, logs_dir=self.logs,
                calendar_refresh_state=state, trading_day_fn=lambda _: None,
                now_fn=lambda: datetime(2027, 1, 4, 14, 16, 30))
        self.assertEqual(action, 'calendar_refresh')
        self.assertFalse(detail['success'])
        self.assertIn('timed out', detail['reason'])
        self.assertEqual(child.call_args.kwargs['timeout'], 90)

    def test_failed_prewarm_has_bounded_retry(self):
        state = self.root / 'prewarm.json'
        first = daemon_tick(
            datetime(2026, 12, 2, 14, 25), root=self.root,
            receipts_dir=self.receipts, logs_dir=self.logs, prewarm_state=state,
            prewarm_fn=lambda: 17, universe_fn=lambda *_: None,
            trading_day_fn=lambda _: True,
            now_fn=lambda: datetime(2026, 12, 2, 14, 25, 5))
        self.assertEqual((first[0], first[1]['attempts'], first[1]['success']),
                         ('prewarm', 1, False))
        self.assertEqual(prewarm_decision(
            datetime(2026, 12, 2, 14, 25, 30), root=self.root, state_path=state,
            universe_fn=lambda *_: None, trading_day_fn=lambda _: True)[0],
            'prewarm_retry_wait')

    def test_stale_complete_calendar_hint_allows_reference_prewarm(self):
        self.assertEqual(prewarm_decision(
            datetime(2026, 12, 2, 14, 25), root=self.root,
            state_path=self.root / 'prewarm.json', universe_fn=lambda *_: None,
            trading_day_fn=lambda _: None, calendar_hint_fn=lambda _: True)[0],
            'prewarm_run')

    def test_kline_prewarm_runs_after_fresh_universe_and_is_rechecked(self):
        state = self.root / 'kline-prewarm.json'
        universe = {'snapshot_id': 'u1', 'codes': ['000001', '600000']}
        statuses = iter([
            {'sufficient': False, 'coverage': 0.0},
            {'sufficient': True, 'coverage': 1.0, 'ready': 2, 'codes': 2,
             'required_date': '2026-12-01'},
        ])
        job = MagicMock(return_value=0)
        action, detail = daemon_tick(
            datetime(2026, 12, 2, 14, 25), root=self.root,
            receipts_dir=self.receipts, logs_dir=self.logs,
            prewarm_state=self.root / 'universe-prewarm.json',
            universe_fn=lambda *_: universe, trading_day_fn=lambda _: True,
            kline_prewarm_state=state, kline_prewarm_fn=job,
            kline_ready_fn=lambda *_: next(statuses),
            now_fn=lambda: datetime(2026, 12, 2, 14, 26))
        self.assertEqual(action, 'kline_prewarm')
        self.assertTrue(detail['success'])
        self.assertEqual(detail['coverage']['coverage'], 1.0)
        job.assert_called_once()

    def test_kline_prewarm_has_independent_bounded_retry(self):
        state = self.root / 'kline-prewarm.json'
        universe = {'snapshot_id': 'u1', 'codes': ['000001']}
        ready = lambda *_: {'sufficient': False, 'coverage': 0.0}
        first = kline_prewarm_decision(
            datetime(2026, 12, 2, 14, 25), root=self.root,
            state_path=state, universe_fn=lambda *_: universe, ready_fn=ready)
        self.assertEqual(first, ('kline_prewarm_run', 1))
        state.write_text(json.dumps({'date': '2026-12-02', 'attempts': 2,
                                     'success': False,
                                     'finished_at_beijing': '2026-12-02T14:25:00'}),
                         encoding='utf-8')
        self.assertEqual(kline_prewarm_decision(
            datetime(2026, 12, 2, 14, 30), root=self.root,
            state_path=state, universe_fn=lambda *_: universe,
            ready_fn=ready)[0], 'kline_prewarm_attempts_exhausted')

    def test_postclose_kline_prewarm_only_runs_after_briefing_success(self):
        briefing, digest = self._briefing()
        write_receipt(self.receipts, {
            'version': 1, 'run_id': '50000000-0000-0000-0000-000000000001',
            'scheduled_date': '2026-12-02', 'phase': 'finished',
            'outcome': 'briefing_ready', 'exit_code': 0,
            'started_at_beijing': '2026-12-02T14:50:00',
            'finished_at_beijing': '2026-12-02T14:51:00',
            'host_status': 'reference', 'briefing_path': str(briefing),
            'briefing_sha256': digest,
        })
        universe = {'snapshot_id': 'u1', 'codes': ['000001']}
        statuses = iter([
            {'sufficient': False, 'coverage': 0.0,
             'required_date': '2026-12-02'},
            {'sufficient': True, 'coverage': 1.0, 'ready': 1, 'codes': 1,
             'required_date': '2026-12-02'},
        ])
        job = MagicMock(return_value=0)
        action, detail = daemon_tick(
            datetime(2026, 12, 2, 15, 10), root=self.root,
            receipts_dir=self.receipts, logs_dir=self.logs,
            kline_prewarm_state=self.root / 'postclose.json',
            kline_prewarm_fn=job, kline_universe_fn=lambda *_: universe,
            kline_ready_fn=lambda *_: next(statuses),
            trading_day_fn=lambda _: True,
            now_fn=lambda: datetime(2026, 12, 2, 15, 11))
        self.assertEqual(action, 'kline_prewarm')
        self.assertTrue(detail['success'])
        self.assertEqual(detail['date'], '2026-12-02')
        job.assert_called_once()

    def test_daemon_writes_post_run_acceptance_snapshot(self):
        path = self.root / 'acceptance.json'
        expected = {'reference_service_ready': True, 'formal_data_ready': False,
                    'model_ready': False, 'production_ready': False, 'version': 1}
        summary = write_acceptance_snapshot(
            date(2026, 12, 2), root=self.root, receipts_dir=self.receipts, path=path,
            audit_fn=lambda *args, **kwargs: expected)
        self.assertEqual(summary, {key: expected[key] for key in summary})
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')), expected)

    def test_daemon_recovers_only_missing_or_stale_post_run_acceptance(self):
        path = self.root / 'acceptance.json'
        day = date(2026, 12, 2)
        self.assertTrue(acceptance_snapshot_needed('run', day, path))
        self.assertTrue(acceptance_snapshot_needed('already_complete', day, path))
        self.assertFalse(acceptance_snapshot_needed('wait_for_window', day, path))
        path.write_text(json.dumps({'version': 1, 'end': '2026-12-01',
            'scheduler': {'days': []}}), encoding='utf-8')
        self.assertTrue(acceptance_snapshot_needed('already_complete', day, path))
        path.write_text(json.dumps({'version': 1, 'end': '2026-12-02',
            'scheduler': {'days': [{'date': '2026-12-02',
                                    'briefing_successes': 1}]}}), encoding='utf-8')
        self.assertFalse(acceptance_snapshot_needed('already_complete', day, path))
        path.write_text('{broken', encoding='utf-8')
        self.assertTrue(acceptance_snapshot_needed('already_complete', day, path))

    def test_daemon_acceptance_accumulates_from_first_successful_run(self):
        for index, day in enumerate(('2026-12-01', '2026-12-02')):
            briefing, digest = self._briefing(day)
            write_receipt(self.receipts, {
                'version': 1,
                'run_id': f'40000000-0000-0000-0000-00000000000{index}',
                'scheduled_date': day, 'phase': 'finished',
                'outcome': 'briefing_ready', 'exit_code': 0,
                'started_at_beijing': day + 'T14:50:00',
                'finished_at_beijing': day + 'T14:50:10',
                'host_status': 'reference', 'briefing_path': str(briefing),
                'briefing_sha256': digest,
            })
        captured = {}
        expected = {'reference_service_ready': False, 'formal_data_ready': False,
                    'model_ready': False, 'production_ready': False, 'version': 1}

        def audit(*args, **kwargs):
            captured['args'], captured['kwargs'] = args, kwargs
            return expected

        write_acceptance_snapshot(
            date(2026, 12, 2), root=self.root, receipts_dir=self.receipts,
            path=self.root / 'rolling.json', audit_fn=audit)
        self.assertEqual(captured['args'][2:4], (date(2026, 12, 1), date(2026, 12, 2)))
        self.assertEqual(captured['kwargs']['minimum_trading_days'], 5)
        self.assertEqual(captured['kwargs']['model_evidence_path'],
                         self.root / 'data' / 'run_state' / 'v5_model_release_evidence.json')
        self.assertEqual(captured['kwargs']['shadow_start'], date(2026, 12, 1))
        self.assertEqual(captured['kwargs']['model_shadow_db'],
                         self.root / 'data' / 'cache' / 'model_shadow_v5.db')

    def test_daemon_acceptance_uses_latest_five_trading_days_but_keeps_long_shadow_history(self):
        days = ('2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04',
                '2026-12-07', '2026-12-08', '2026-12-09')
        for index, day in enumerate(days):
            briefing, digest = self._briefing(day)
            write_receipt(self.receipts, {
                'version': 1,
                'run_id': f'50000000-0000-0000-0000-{index:012d}',
                'scheduled_date': day, 'phase': 'finished',
                'outcome': 'briefing_ready', 'exit_code': 0,
                'started_at_beijing': day + 'T14:50:00',
                'finished_at_beijing': day + 'T14:50:10',
                'host_status': 'reference', 'briefing_path': str(briefing),
                'briefing_sha256': digest,
            })
        captured = {}

        def trading(day):
            return day.weekday() < 5

        def audit(*args, **kwargs):
            captured['args'], captured['kwargs'] = args, kwargs
            return {'reference_service_ready': False, 'formal_data_ready': False,
                    'model_ready': False, 'production_ready': False}

        write_acceptance_snapshot(
            date(2026, 12, 9), root=self.root, receipts_dir=self.receipts,
            path=self.root / 'rolling.json', trading_day_fn=trading, audit_fn=audit)
        self.assertEqual(captured['args'][2:4], (date(2026, 12, 3), date(2026, 12, 9)))
        self.assertEqual(captured['kwargs']['shadow_start'], date(2026, 12, 1))
        self.assertIs(captured['kwargs']['trading_day_fn'], trading)

    def test_daemon_acceptance_rejects_corrupt_receipt_with_clear_error(self):
        self.receipts.mkdir(parents=True)
        broken = self.receipts / '2026-12-02_broken.json'
        broken.write_text('{broken', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, r'调度回执不可解析.*broken.json'):
            write_acceptance_snapshot(
                date(2026, 12, 2), root=self.root, receipts_dir=self.receipts,
                path=self.root / 'rolling.json', audit_fn=lambda *args, **kwargs: {})

    def test_scheduled_eod_persists_exact_quote_snapshot_and_blocks_on_failure(self):
        import pandas as pd
        frame = pd.DataFrame([{'code': '000001', 'quote_time': '20261202145000',
                               'quote_received_at': '2026-12-02T14:50:01', 'price': 10,
                               'volume': 100, 'amount': 1000, 'bid1_price': 9.99,
                               'bid1_qty_raw': 1, 'ask1_price': 10.01, 'ask1_qty_raw': 2}])
        frame.attrs.update(expected_codes=1, universe_snapshot_id='u1',
                           universe_observed_at='2026-12-02T14:25:00', universe_source='test',
                           universe_codes=('000001',))
        strategy = MagicMock(_last_quote_snapshot=frame,
                             _last_quote_completed_at=datetime(2026, 12, 2, 14, 50, 2))
        path = self.root / 'intraday.db'
        with patch.dict('os.environ', {'V5_SCHEDULER_RUN_ID': 'run-1',
                                       'V5_SCHEDULED_DATE': '2026-12-02',
                                       'V5_INTRADAY_DB': str(path)}, clear=False):
            result = _persist_scheduler_snapshot(strategy, [{'skip_reason': 'model gate'}])
        self.assertEqual(result[0]['intraday_snapshot_rows'], 1)
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute('select scheduler_run_id,decision_eligible from intraday_snapshots_v5').fetchone(),
                             ('run-1', 1))
        with patch.dict('os.environ', {'V5_SCHEDULER_RUN_ID': 'run-2',
                                       'V5_SCHEDULED_DATE': '2026-12-03',
                                       'V5_INTRADAY_DB': str(self.root / 'bad.db')}, clear=False):
            blocked = _persist_scheduler_snapshot(strategy, [{'code': '000001'}])
        self.assertIn('生产快照证据熔断', blocked[0]['skip_reason'])

    def test_late_snapshot_is_preserved_but_cannot_be_formal(self):
        import pandas as pd
        frame = pd.DataFrame([{'code': '000001', 'quote_time': '20261202150959',
                               'quote_received_at': '2026-12-02T15:10:00', 'price': 10,
                               'volume': 100, 'amount': 1000, 'bid1_price': 9.99,
                               'bid1_qty_raw': 1, 'ask1_price': 10.01, 'ask1_qty_raw': 2}])
        frame.attrs.update(expected_codes=1, universe_snapshot_id='u2',
                           universe_observed_at='2026-12-02T14:45:00', universe_source='test',
                           universe_codes=('000001',))
        strategy = MagicMock(_last_quote_snapshot=frame,
                             _last_quote_completed_at=datetime(2026, 12, 2, 15, 10, 1))
        path = self.root / 'late.db'
        with patch.dict('os.environ', {'V5_SCHEDULER_RUN_ID': 'run-late',
                                       'V5_SCHEDULED_DATE': '2026-12-02',
                                       'V5_INTRADAY_DB': str(path)}, clear=False):
            result = _persist_scheduler_snapshot(strategy, [{'code': '000001'}])
        self.assertIn('不具备正式决策资格', result[0]['skip_reason'])
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute('select decision_eligible from intraday_snapshots_v5').fetchone()[0], 0)

    def test_pre_schedule_reference_collection_preserves_ineligible_snapshot(self):
        import pandas as pd
        frame = pd.DataFrame([{'code': '000001', 'quote_time': '20261203091500',
                               'quote_received_at': '2026-12-03T09:15:01', 'price': 10,
                               'volume': 100, 'amount': 1000, 'bid1_price': 9.99,
                               'bid1_qty_raw': 1, 'ask1_price': 10.01, 'ask1_qty_raw': 2}])
        frame.attrs.update(expected_codes=1, universe_snapshot_id='u-pre',
                           universe_observed_at='2026-12-03T09:14:00', universe_source='test',
                           universe_codes=('000001',))
        engine = MagicMock()
        engine.get_all_quotes.return_value = frame
        path = self.root / 'pre-schedule.db'
        with patch.dict('os.environ', {'V5_SCHEDULER_RUN_ID': 'run-pre',
                                       'V5_SCHEDULED_DATE': '2026-12-03',
                                       'V5_INTRADAY_DB': str(path)}, clear=False), \
             patch('scripts.eod_stock_picker.DataEngine', return_value=engine), \
             patch('core.trading_calendar.beijing_now',
                   return_value=datetime(2026, 12, 3, 9, 15, 2)):
            result = _collect_reference_quotes()
        self.assertIs(result, frame)
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute(
                'select scheduler_run_id,decision_eligible from intraday_snapshots_v5').fetchone(),
                ('run-pre', 0))
            self.assertEqual(conn.execute('select count(*) from intraday_quotes_v5').fetchone()[0], 1)

    def test_missing_universe_provenance_preserves_ineligible_quote_evidence(self):
        import pandas as pd
        frame = pd.DataFrame([{'code': '000001', 'quote_time': '20261202145000',
                               'quote_received_at': '2026-12-02T14:50:01', 'price': 10,
                               'volume': 100, 'amount': 1000, 'bid1_price': 9.99,
                               'bid1_qty_raw': 1, 'ask1_price': 10.01, 'ask1_qty_raw': 2}])
        frame.attrs['expected_codes'] = 1
        strategy = MagicMock(_last_quote_snapshot=frame,
                             _last_quote_completed_at=datetime(2026, 12, 2, 14, 50, 2))
        path = self.root / 'missing-universe.db'
        with patch.dict('os.environ', {'V5_SCHEDULER_RUN_ID': 'run-no-universe',
                                       'V5_SCHEDULED_DATE': '2026-12-02',
                                       'V5_INTRADAY_DB': str(path)}, clear=False):
            result = _persist_scheduler_snapshot(strategy, [{'code': '000001'}])
        self.assertIn('不具备正式决策资格', result[0]['skip_reason'])
        self.assertIn('股票池缺少可追溯', result[0]['skip_reason'])
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute(
                'select scheduler_run_id,decision_eligible from intraday_snapshots_v5').fetchone(),
                ('run-no-universe', 0))
            self.assertEqual(conn.execute('select count(*) from intraday_quotes_v5').fetchone()[0], 1)
            self.assertEqual(conn.execute('select count(*) from intraday_universe_refs_v5').fetchone()[0], 0)

    def test_partial_quote_response_uses_complete_universe_for_coverage(self):
        import pandas as pd
        frame = pd.DataFrame([{'code': '000001', 'quote_time': '20261202145000',
                               'quote_received_at': '2026-12-02T14:50:01', 'price': 10,
                               'volume': 100, 'amount': 1000, 'bid1_price': 9.99,
                               'bid1_qty_raw': 1, 'ask1_price': 10.01, 'ask1_qty_raw': 2}])
        frame.attrs.update(expected_codes=2, universe_snapshot_id='u-partial',
                           universe_observed_at='2026-12-02T14:45:00', universe_source='test',
                           universe_codes=('000001', '600000'))
        strategy = MagicMock(_last_quote_snapshot=frame,
                             _last_quote_completed_at=datetime(2026, 12, 2, 14, 50, 2))
        path = self.root / 'partial.db'
        with patch.dict('os.environ', {'V5_SCHEDULER_RUN_ID': 'run-partial',
                                       'V5_SCHEDULED_DATE': '2026-12-02',
                                       'V5_INTRADAY_DB': str(path)}, clear=False):
            result = _persist_scheduler_snapshot(strategy, [{'code': '000001'}])
        self.assertIn('不具备正式决策资格', result[0]['skip_reason'])
        self.assertIn('覆盖不足', result[0]['skip_reason'])
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute(
                'select expected_codes,received_codes,decision_eligible from intraday_snapshots_v5').fetchone(),
                (2, 1, 0))
            self.assertEqual(conn.execute(
                'select universe_id from intraday_universe_refs_v5').fetchone()[0], 'u-partial')

    def test_eligible_snapshot_records_shadow_scores_in_separate_database(self):
        import pandas as pd
        frame = pd.DataFrame([
            {'code': '000001', 'name': '甲公司', 'quote_time': '20261202145000',
             'quote_received_at': '2026-12-02T14:50:01', 'price': 10,
             'pre_close': 9.8, 'open': 9.9, 'high': 10.1, 'low': 9.5,
             'pct_chg': 2, 'turnover': 1, 'volume_ratio': 1.2,
             'volume': 100, 'amount': 1000, 'bid1_price': 9.99,
             'bid1_qty_raw': 1, 'ask1_price': 10.01, 'ask1_qty_raw': 2},
            {'code': '000002', 'name': '乙公司', 'quote_time': '20261202145000',
             'quote_received_at': '2026-12-02T14:50:01', 'price': 9.6,
             'pre_close': 9.8, 'open': 9.7, 'high': 10.2, 'low': 9.5,
             'pct_chg': -2, 'turnover': 1, 'volume_ratio': 1.2,
             'volume': 100, 'amount': 1000, 'bid1_price': 9.59,
             'bid1_qty_raw': 1, 'ask1_price': 9.61, 'ask1_qty_raw': 2},
        ])
        frame.attrs.update(expected_codes=2, universe_snapshot_id='u-shadow',
                           universe_observed_at='2026-12-02T14:30:00', universe_source='test',
                           universe_codes=('000001', '000002'))
        strategy = MagicMock(_last_quote_snapshot=frame,
                             _last_quote_completed_at=datetime(2026, 12, 2, 14, 50, 2),
                             _last_diagnostics={'top_pool': [
                                 {'code': '000001', 'score': 72,
                                  'factor_scores': {'hot_theme': 80, 'liq_dev': 60,
                                                    'reversal_20d': 55, 'volatility': 70}},
                                 {'code': '000002', 'score': 68,
                                  'factor_scores': {'hot_theme': 40, 'liq_dev': 90,
                                                    'reversal_20d': 75, 'volatility': 65}},
                             ]})
        intraday = self.root / 'shadow-quotes.db'
        shadow = self.root / 'shadow-scores.db'
        model_shadow = self.root / 'model-shadow.db'
        challenger = {
            'version': 1, 'model_id': 'elastic_net_return_proxy_v1',
            'model_family': 'ElasticNet', 'training_data_convention': 'daily_close_proxy',
            'release_eligible': False, 'features': ['hot_theme', 'liq_dev'],
            'train_end_exclusive': '2026-06-30T00:00:00', 'train_rows': 100,
            'train_days': 20, 'imputer_median': [50.0, 50.0],
            'scaler_mean': [50.0, 50.0], 'scaler_scale': [10.0, 10.0],
            'coefficients': [0.01, -0.01], 'intercept': 0.0, 'alpha': 0.001,
            'l1_ratio': 0.5, 'warning': 'shadow only',
            'metadata': {'forward_activation_not_before': '2026-12-02T14:50:00'},
        }
        challenger['artifact_hash'] = challenger_artifact_hash(challenger)
        artifact_path = self.root / 'challenger.json'
        artifact_path.write_text(json.dumps(challenger), encoding='utf-8')
        with patch.dict('os.environ', {'V5_SCHEDULER_RUN_ID': 'run-shadow',
                                       'V5_SCHEDULED_DATE': '2026-12-02',
                                       'V5_INTRADAY_DB': str(intraday),
                                       'V5_TAIL_SHADOW_DB': str(shadow),
                                       'V5_MODEL_SHADOW_DB': str(model_shadow),
                                       'V5_MODEL_CHALLENGER_ARTIFACT': str(artifact_path)},
                        clear=False):
            result = _persist_scheduler_snapshot(strategy, [{'skip_reason': 'model gate'}])
        self.assertEqual(result[0]['tail_shadow_score_rows'], 4)
        self.assertEqual(result[0]['model_shadow_feature_rows'], 2)
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(shadow)) as conn:
            self.assertEqual(conn.execute('select count(*) from tail_shadow_scores_v5').fetchone()[0], 4)
        with closing(sqlite3.connect(model_shadow)) as conn:
            self.assertEqual(conn.execute('select count(*) from model_shadow_features_v5').fetchone()[0], 2)
            scores = json.loads(conn.execute(
                'select challenger_scores_json from model_shadow_features_v5 limit 1').fetchone()[0])
            self.assertEqual(set(scores), {'elastic_net_return_proxy_v1'})


if __name__ == '__main__':
    unittest.main()
