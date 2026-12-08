"""冷启动分批续传、超时分层与回执语义的回归测试。

全部离线：BaoStock 的两个取数入口都被 stub 掉，不联网、不真的登录。
覆盖四件事：分批把一次冷启动拆成可续跑的多批并写 progress、同一批重跑
幂等不重复写快照、部分完成只能写 success=false + status=partial，以及守护
进程对「冷启动批」和「日常增量批」用两档不同的超时上限。
"""
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from scripts.prewarm_v5_kline import (COLD_START_BATCH_CODES,
                                      MIN_HISTORY_SESSIONS,
                                      PUBLISH_READY_TIME, _published_day, main,
                                      next_batch_offset, warm_bulk_cache)

CODES = ['600000', '600001', '600002', '600003', '600004', '600005']


def session_strings(periods=70, end='2026-11-10'):
    """被 patch 掉的交易日历：连续工作日。"""
    return [item.date().isoformat()
            for item in pd.bdate_range(end=end, periods=periods)]


def bar_rows(days, price=10.0):
    """构造一整段日线行，字段与 BaoStock 解析结果保持一致。"""
    return [{'date': day.isoformat(), 'open': price, 'high': price + 1,
             'low': price - 1, 'close': price, 'volume': 1000.0,
             'amount': 10000.0, 'preclose': price} for day in days]


def code_fetch(record=None, skip=()):
    """逐票通道的假实现：只返回本次请求的代码，并记下每批拿了哪些代码。"""
    def fetch(days, wanted):
        requested = [str(code) for code in wanted]
        if record is not None:
            record.append(requested)
        return ({code: bar_rows(list(days)) for code in requested
                 if code not in skip},
                {day.isoformat(): len(requested) for day in days})
    return fetch


def bulk_fetch(record=None, skip=()):
    """bulk 通道的假实现：和真实接口一样，一次请求的成本只跟交易日有关。"""
    def fetch(days, codes):
        requested = [str(code) for code in codes]
        if record is not None:
            record.append([day.isoformat() for day in days])
        return ({code: bar_rows(list(days)) for code in requested
                 if code not in skip},
                {day.isoformat(): len(requested) for day in days})
    return fetch


def fixed_now():
    """固定到盘后，避开 14:45-15:00 的禁跑窗口。"""
    return datetime(2026, 11, 11, 16, 0)


class ColdStartBatchTests(unittest.TestCase):
    """分批本身：批大小、progress、幂等重跑与通道选择。"""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.path = Path(self._directory.name) / 'bars.db'
        self.sessions = session_strings()
        self.required = date.fromisoformat(self.sessions[-1])

    def _warm(self, record=None, *, batch_size=2, batch_offset=0, codes=CODES,
              fetch_codes=None, fetch_days=None, retrieved=None):
        with patch('core.trading_calendar.trading_days',
                   return_value=self.sessions):
            return warm_bulk_cache(
                self.path, codes, self.required, retrieved or datetime(2026, 11, 10, 16),
                bootstrap_sessions=MIN_HISTORY_SESSIONS,
                fetch_days=fetch_days or bulk_fetch(),
                fetch_codes=(code_fetch(record=record) if fetch_codes is None
                             else fetch_codes),
                batch_size=batch_size, batch_offset=batch_offset)

    def test_batch_size_keeps_one_batch_inside_the_job_timeout(self):
        # 推算写在 COLD_START_BATCH_CODES 的注释里：1.34 秒/票 × 300 只 ≈ 402 秒，
        # 低于 600 秒安全线，也远低于守护进程的 900 秒增量上限；5222 只约 18 批。
        self.assertEqual(COLD_START_BATCH_CODES, 300)
        self.assertLess(1.34 * COLD_START_BATCH_CODES, 600)
        self.assertLess(1.34 * COLD_START_BATCH_CODES, 900)
        self.assertEqual(-(-5222 // COLD_START_BATCH_CODES), 18)

    def test_first_batch_only_fetches_its_own_slice(self):
        calls = []
        result = self._warm(record=calls, batch_size=2)
        self.assertTrue(result['cold_start'])
        self.assertEqual(result['status'], 'written')
        self.assertEqual(result['batch_codes'], 2)
        self.assertEqual(calls, [CODES[:2]])
        progress = result['progress']
        self.assertEqual(progress['total_codes'], len(CODES))
        self.assertEqual(progress['done_codes'], 2)
        self.assertEqual(progress['remaining_codes'], len(CODES) - 2)
        self.assertEqual(progress['batch_size'], 2)
        self.assertEqual(progress['batch_offset'], 0)
        self.assertEqual(progress['batch_index'], 0)
        self.assertEqual(progress['batches_total'], 3)
        self.assertEqual(progress['window_start'], self.sessions[-MIN_HISTORY_SESSIONS])
        self.assertEqual(progress['window_end'], self.sessions[-1])
        self.assertEqual(progress['required_date'], self.sessions[-1])
        self.assertAlmostEqual(progress['ratio'], 2 / len(CODES))

    def test_second_batch_continues_from_checkpoint(self):
        self._warm(record=[], batch_size=2)
        offset = next_batch_offset(self.path, CODES, self.required,
                                   datetime(2026, 11, 10, 16))
        self.assertEqual(offset, 2)
        calls = []
        result = self._warm(record=calls, batch_size=2, batch_offset=offset)
        self.assertEqual(calls, [CODES[2:4]])
        self.assertEqual(result['progress']['done_codes'], 4)
        self.assertEqual(result['progress']['remaining_codes'], 2)
        self.assertEqual(result['progress']['batch_index'], 1)

    def test_rerunning_the_same_batch_is_idempotent(self):
        first = self._warm(record=[], batch_size=2)
        self.assertEqual(first['written'], 2)
        calls = []
        again = self._warm(record=calls, batch_size=2)
        # 已到 60 日深度的代码被跳过：不再取数、不再写快照、不撞采集时间冲突。
        self.assertEqual(calls, [])
        self.assertEqual(again['status'], 'already_ready')
        self.assertEqual(again['written'], 0)
        self.assertEqual(again['bars'], 0)
        self.assertEqual(again['progress']['done_codes'], 2)
        self.assertEqual(again['progress']['remaining_codes'], len(CODES) - 2)

    def test_running_every_batch_reaches_full_depth(self):
        offset = 0
        rounds = 0
        while offset < len(CODES):
            result = self._warm(record=[], batch_size=2, batch_offset=offset)
            rounds += 1
            self.assertLessEqual(rounds, len(CODES))
            offset = next_batch_offset(self.path, CODES, self.required,
                                       datetime(2026, 11, 10, 16))
        self.assertEqual(offset, len(CODES))
        final = self._warm(record=[], batch_size=2, batch_offset=0)
        self.assertEqual(final['status'], 'already_ready')
        self.assertEqual(final['progress']['remaining_codes'], 0)
        self.assertEqual(final['progress']['done_codes'], len(CODES))
        self.assertEqual(final['deep_coverage'], 1.0)

    def test_incremental_day_stays_on_bulk_transport(self):
        self._warm(record=[], batch_size=0, retrieved=datetime(2026, 11, 10, 16))
        next_session = date.fromisoformat(self.sessions[-1]) + timedelta(days=1)
        all_sessions = self.sessions + [next_session.isoformat()]
        bulk_calls, code_calls = [], []
        with patch('core.trading_calendar.trading_days',
                   return_value=all_sessions), \
             patch('core.trading_calendar.last_trading_day_readonly',
                   return_value=self.required):
            result = warm_bulk_cache(
                self.path, CODES, next_session, datetime(2026, 11, 11, 16),
                fetch_days=bulk_fetch(record=bulk_calls),
                fetch_codes=code_fetch(record=code_calls),
                batch_size=COLD_START_BATCH_CODES)
        # 日常增量只有一天：bulk 通道 100.9 秒/日，继续受 900 秒上限约束，
        # 分批参数不能把它误切到逐票通道上去；也不能把它切成「每批 300 只」，
        # 否则每跑一次只补 300 只票的一天，remaining 永远归不了零、回执永远 partial。
        self.assertFalse(result['cold_start'])
        self.assertEqual(result['sessions_fetched'], 1)
        self.assertEqual(len(bulk_calls), 1)
        self.assertEqual(len(bulk_calls[0]), 1)
        self.assertEqual(code_calls, [])
        self.assertEqual(result['batch_codes'], len(CODES))
        self.assertEqual(result['progress']['done_codes'], len(CODES))
        self.assertEqual(result['progress']['remaining_codes'], 0)


class PrewarmReceiptSemanticsTests(unittest.TestCase):
    """main() 层的回执语义：部分完成绝不能写成 success。"""

    def _run(self, directory, args, fetch):
        db = Path(directory) / 'bars.db'
        receipt = Path(directory) / 'v5_kline_prewarm.json'
        with patch('core.trading_calendar.trading_days',
                   return_value=session_strings()), \
             patch('core.trading_calendar.beijing_now',
                   return_value=fixed_now()), \
             patch('core.data_engine.DataEngine', return_value=object()), \
             patch('core.trading_calendar.is_trading_day_readonly',
                   return_value=True), \
             patch('core.trading_calendar.last_trading_day_readonly',
                   return_value=date(2026, 11, 9)), \
             patch('scripts.prewarm_v5_kline.fetch_baostock_code_history', fetch):
            code = main(['--db', str(db), '--receipt', str(receipt),
                         '--required-date', '2026-11-10'] + list(args))
        return code, json.loads(receipt.read_text(encoding='utf-8'))

    def test_partial_batch_writes_success_false_with_progress(self):
        with tempfile.TemporaryDirectory() as directory:
            code, saved = self._run(
                directory, ['--batch-size', '1', '--codes', '600000,000001'],
                lambda days, wanted, workers=1: code_fetch()(days, wanted))
            self.assertEqual(code, 1)
            self.assertFalse(saved['success'])
            self.assertEqual(saved['status'], 'partial')
            self.assertTrue(saved['partial'])
            progress = saved['progress']
            self.assertEqual(progress['total_codes'], 2)
            self.assertEqual(progress['done_codes'], 1)
            self.assertEqual(progress['remaining_codes'], 1)
            self.assertEqual(progress['batch_size'], 1)
            self.assertEqual(progress['batches_total'], 2)
            self.assertEqual(progress['window_start'], session_strings()[-60])
            self.assertEqual(progress['window_end'], '2026-11-10')
            self.assertTrue(any('冷启动未完成' in item for item in saved['errors']))
            self.assertIn('剩余 1 只', saved['errors'][0])

    def test_resume_finishes_and_only_then_reports_success(self):
        calls = []
        fetch = lambda days, wanted, workers=1: code_fetch(record=calls)(days, wanted)
        with tempfile.TemporaryDirectory() as directory:
            first, saved = self._run(
                directory, ['--batch-size', '1', '--codes', '600000,000001'], fetch)
            self.assertEqual(first, 1)
            self.assertEqual(calls, [['000001']])
            self.assertFalse(saved['success'])
            self.assertTrue(saved['partial'])
            second, saved = self._run(
                directory, ['--batch-size', '1', '--codes', '600000,000001'], fetch)
            self.assertEqual(second, 0)
            # 第二批只补剩下的那只，已经到 60 日深度的代码不再重复取数。
            self.assertEqual(calls, [['000001'], ['600000']])
            self.assertTrue(saved['success'])
            self.assertFalse(saved['partial'])
            self.assertEqual(saved['status'], 'written')
            self.assertEqual(saved['errors'], [])
            self.assertEqual(saved['attempts'], 2)
            self.assertEqual(saved['progress']['done_codes'], 2)
            self.assertEqual(saved['progress']['remaining_codes'], 0)

    def test_skipped_code_never_reports_success(self):
        with tempfile.TemporaryDirectory() as directory:
            code, saved = self._run(
                directory, ['--batch-size', '5', '--codes', '600000,000001'],
                lambda days, wanted, workers=1: code_fetch(skip=('600000',))(days, wanted))
            self.assertEqual(code, 1)
            self.assertFalse(saved['success'])
            self.assertEqual(saved['status'], 'failed')
            self.assertIn('可写日线快照覆盖不足', saved['errors'][0])


def weekday_only(day=None):
    """被 patch 掉的 last_trading_day_readonly：把周末退到周五，其余原样。"""
    if day is None:
        day = date(2026, 11, 11)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


class PublishedDayTests(unittest.TestCase):
    """发布延迟：15:30 只能拿到上一交易日的 baostock 日线。"""

    def test_today_before_publish_ready_falls_back(self):
        target, lag = _published_day(date(2026, 11, 11),
                                     datetime(2026, 11, 11, 15, 30))
        self.assertEqual(target, date(2026, 11, 10))
        self.assertTrue(lag)

    def test_today_after_publish_ready_stays(self):
        target, lag = _published_day(date(2026, 11, 11),
                                     datetime(2026, 11, 11, 19, 30))
        self.assertEqual(target, date(2026, 11, 11))
        self.assertFalse(lag)

    def test_publish_ready_boundary_is_inclusive(self):
        target, lag = _published_day(date(2026, 11, 11),
                                     datetime(2026, 11, 11, 19, 0))
        self.assertEqual(target, date(2026, 11, 11))
        self.assertFalse(lag)
        self.assertEqual(PUBLISH_READY_TIME.strftime('%H:%M'), '19:00')

    def test_older_required_date_is_never_rewritten(self):
        target, lag = _published_day(date(2026, 11, 4),
                                     datetime(2026, 11, 11, 15, 30))
        self.assertEqual(target, date(2026, 11, 4))
        self.assertFalse(lag)

    def test_unknown_required_date_stays_none(self):
        self.assertEqual(_published_day(None, datetime(2026, 11, 11, 15, 30)),
                         (None, False))


class PublishLagReceiptTests(unittest.TestCase):
    """main() 层：回退到上一交易日，并在回执里说明为什么。"""

    def _run(self, directory, now, required_date, sessions_end='2026-11-10'):
        db = Path(directory) / 'bars.db'
        receipt = Path(directory) / 'v5_kline_prewarm.json'
        with patch('core.trading_calendar.trading_days',
                   return_value=session_strings(end=sessions_end)), \
             patch('core.trading_calendar.beijing_now', return_value=now), \
             patch('core.trading_calendar.is_trading_day_readonly',
                   return_value=True), \
             patch('core.trading_calendar.last_trading_day_readonly',
                   return_value=date(2026, 11, 9)), \
             patch('core.trading_calendar.last_trading_day_readonly',
                   side_effect=weekday_only), \
             patch('core.data_engine.DataEngine', return_value=object()), \
             patch('scripts.prewarm_v5_kline.fetch_baostock_code_history',
                   lambda days, wanted, workers=1: code_fetch()(days, wanted)):
            code = main(['--db', str(db), '--receipt', str(receipt),
                         '--codes', '600000,000001',
                         '--required-date', required_date])
        return code, json.loads(receipt.read_text(encoding='utf-8'))

    def test_afternoon_run_falls_back_to_previous_session(self):
        with tempfile.TemporaryDirectory() as directory:
            code, saved = self._run(directory, datetime(2026, 11, 11, 15, 30),
                                    '2026-11-11')
            self.assertEqual(code, 0)
            self.assertTrue(saved['publish_lag'])
            self.assertEqual(saved['date'], '2026-11-10')
            self.assertEqual(saved['calendar_date'], '2026-11-11')
            self.assertIn('尚未发布 2026-11-11', saved['note'])
            self.assertIn('2026-11-10', saved['note'])
            self.assertEqual(saved['progress']['window_end'], '2026-11-10')

    def test_evening_run_keeps_the_same_day(self):
        with tempfile.TemporaryDirectory() as directory:
            code, saved = self._run(directory, datetime(2026, 11, 11, 19, 30),
                                    '2026-11-11', sessions_end='2026-11-11')
            self.assertEqual(code, 0)
            self.assertFalse(saved['publish_lag'])
            self.assertEqual(saved['date'], '2026-11-11')
            self.assertEqual(saved['calendar_date'], '2026-11-11')
            self.assertEqual(saved['note'], '')


class ColdStartTimeoutLayeringTests(unittest.TestCase):
    """守护进程：冷启动批走宽上限，日常增量批继续受 900 秒约束。"""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)

    def _state(self, name, **fields):
        path = self.root / name
        path.write_text(json.dumps(fields), encoding='utf-8')
        return path

    def test_cold_start_partial_detection(self):
        from scripts.run_v5_scheduler_daemon import _cold_start_partial
        self.assertTrue(_cold_start_partial({'partial': True}))
        self.assertTrue(_cold_start_partial({'progress': {'remaining_codes': 12}}))
        self.assertFalse(_cold_start_partial(
            {'partial': False, 'progress': {'remaining_codes': 0}}))
        self.assertFalse(_cold_start_partial({'progress': {'remaining_codes': '3'}}))
        self.assertFalse(_cold_start_partial({'progress': {'remaining_codes': True}}))
        self.assertFalse(_cold_start_partial({'progress': None}))
        self.assertFalse(_cold_start_partial({}))
        self.assertFalse(_cold_start_partial(None))

    def test_incremental_batch_keeps_narrow_timeout(self):
        from scripts.run_v5_scheduler_daemon import (KLINE_PREWARM_TIMEOUT_SECONDS,
                                                    _kline_prewarm_timeout)
        day = date(2026, 12, 2)
        self.assertEqual(KLINE_PREWARM_TIMEOUT_SECONDS, 900)
        incremental = self._state(
            'incremental.json', date=day.isoformat(), attempts=1, success=False,
            finished_at_beijing='2026-12-02T15:20:00',
            progress={'total_codes': 5222, 'done_codes': 5222, 'remaining_codes': 0})
        self.assertEqual(_kline_prewarm_timeout(incremental, day),
                         KLINE_PREWARM_TIMEOUT_SECONDS)
        self.assertEqual(_kline_prewarm_timeout(self.root / 'missing.json', day),
                         KLINE_PREWARM_TIMEOUT_SECONDS)
        broken = self.root / 'broken.json'
        broken.write_text('{', encoding='utf-8')
        self.assertEqual(_kline_prewarm_timeout(broken, day),
                         KLINE_PREWARM_TIMEOUT_SECONDS)

    def test_cold_start_batch_gets_wide_timeout(self):
        from scripts.run_v5_scheduler_daemon import (_kline_prewarm_timeout,
                                                    KLINE_COLD_START_TIMEOUT_SECONDS)
        day = date(2026, 12, 2)
        self.assertEqual(KLINE_COLD_START_TIMEOUT_SECONDS, 3600)
        cold = self._state(
            'cold.json', date=day.isoformat(), attempts=3, success=False,
            finished_at_beijing='2026-12-02T15:20:00', partial=True,
            progress={'total_codes': 5222, 'done_codes': 900,
                      'remaining_codes': 4322})
        self.assertEqual(_kline_prewarm_timeout(cold, day),
                         KLINE_COLD_START_TIMEOUT_SECONDS)

    def test_cold_start_attempts_use_wider_limit(self):
        from scripts.run_v5_scheduler_daemon import (KLINE_COLD_START_MAX_BATCHES,
                                                    kline_prewarm_decision)
        day = '2026-12-02'
        universe = lambda *_: {'codes': ['000001', '600000']}
        ready = lambda *_: {'sufficient': False, 'required_date': day}
        now = datetime(2026, 12, 2, 15, 20)
        cold = self._state(
            'cold.json', date=day, attempts=18, success=False,
            finished_at_beijing='2026-12-02T15:15:00', partial=True,
            progress={'total_codes': 5222, 'done_codes': 5400,
                      'remaining_codes': 1822})
        self.assertEqual(
            kline_prewarm_decision(now, root=self.root, state_path=cold,
                                   universe_fn=universe, ready_fn=ready),
            ('kline_prewarm_run', 19))
        self.assertGreater(KLINE_COLD_START_MAX_BATCHES, 18)
        exhausted = self._state(
            'cold.json', date=day, attempts=KLINE_COLD_START_MAX_BATCHES,
            success=False, finished_at_beijing='2026-12-02T15:15:00', partial=True,
            progress={'total_codes': 5222, 'done_codes': 5400,
                      'remaining_codes': 1822})
        self.assertEqual(
            kline_prewarm_decision(now, root=self.root, state_path=exhausted,
                                   universe_fn=universe, ready_fn=ready)[0],
            'kline_prewarm_attempts_exhausted')
        incremental = self._state(
            'incremental.json', date=day, attempts=2, success=False,
            finished_at_beijing='2026-12-02T15:15:00')
        self.assertEqual(
            kline_prewarm_decision(now, root=self.root, state_path=incremental,
                                   universe_fn=universe, ready_fn=ready)[0],
            'kline_prewarm_attempts_exhausted')


class LoginStateDegradationTests(unittest.TestCase):
    """并发共用 BaoStock 登录态会互相踢下线：必须降级单进程重试，不能静默丢票。"""

    def test_parallel_login_loss_degrades_to_single_process(self):
        from scripts import prewarm_v5_kline as prewarm_module
        days = [date(2026, 11, 10)]
        calls = []

        def fake_chunks(codes, day_strings, workers):
            calls.append((list(codes), workers))
            if workers > 1:
                return {}, [(code, '用户未登录') for code in codes]
            return ({code: [{'date': day_strings[0]}] for code in codes}, [])

        with patch.object(prewarm_module, '_fetch_code_chunks', fake_chunks):
            rows, day_counts = prewarm_module.fetch_baostock_code_history(
                days, ['600000', '600001'], workers=3)
        self.assertEqual([item[1] for item in calls], [3, 1])
        self.assertEqual(sorted(rows), ['600000', '600001'])
        self.assertEqual(day_counts, {'2026-11-10': 2})

    def test_default_workers_stays_single_process(self):
        import inspect
        from scripts import prewarm_v5_kline as prewarm_module
        signature = inspect.signature(prewarm_module.fetch_baostock_code_history)
        self.assertEqual(signature.parameters['workers'].default, 1)


if __name__ == '__main__':
    unittest.main()

# 注意：本文件曾被同一秒内的两次写入撞上过 __pycache__ 的新鲜度判定（mtime 秒级 +
# 字节数不变 → 旧 .pyc 仍被判为有效）。改动本文件时请保证字节数或 mtime 秒数变化。
