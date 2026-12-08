"""冷启动「已尽力」判据的回归测试。

背景：全市场有 105 只票在 60 个交易日窗口里根本拿不到 60 根日线（最少的只有 3
根），只按深度算完成度的话冷启动永远剩四千多只、回执永远 success=false，而
next_batch_offset 会一直停在同一处原地打转。这里钉住三件事：
1. 只有「真的取到过数据、只是不够深」才算失败记录，一根都没取到的绝不落定；
2. 连续失败到 FAILED_ATTEMPTS_TO_SETTLE 才落定，一次抖动不能把票判死；
3. 落定后 next_batch_offset 会越过它们，main() 的 remaining 也随之归零。
"""
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from scripts.prewarm_v5_kline import (ATTEMPTED_STALE_DAYS, FAILED_ATTEMPTS_TO_SETTLE,
                                      MIN_HISTORY_SESSIONS, _carry_failures,
                                      _merge_failures, _prune_settled,
                                      _settled_codes, _settled_count,
                                      _settled_failures, main, next_batch_offset,
                                      warm_bulk_cache)


def session_strings(periods=70, end='2026-11-10'):
    return [item.date().isoformat()
            for item in pd.bdate_range(end=end, periods=periods)]


def short_fetch(bars=30, record=None, empty=()):
    """只返回最近 bars 根日线的假通道：模拟「数据源就给不出 60 根」。"""
    def fetch(days, wanted):
        days = list(days)
        requested = [str(code) for code in wanted]
        if record is not None:
            record.append(requested)
        rows = {code: [{'date': day.isoformat(), 'open': 10.0, 'high': 11.0,
                        'low': 9.0, 'close': 10.0, 'volume': 1000.0,
                        'amount': 10000.0, 'preclose': 10.0}
                       for day in days[-bars:]]
                for code in requested if code not in empty}
        return rows, {day.isoformat(): len(requested) for day in days[-bars:]}
    return fetch


class SettleHelperTests(unittest.TestCase):
    """失败表本身：收什么、丢什么、什么时候算落定。"""

    today = date(2026, 12, 4)

    def test_keeps_short_history_within_window(self):
        kept = _settled_failures(
            {'600000': {'attempts': 1, 'date': '2026-12-03', 'bars': 35}},
            self.today)
        self.assertEqual(sorted(kept), ['600000'])
        self.assertEqual(kept['600000']['attempts'], 1)
        self.assertEqual(kept['600000']['bars'], 35)

    def test_drops_zero_bars_and_deep_history(self):
        # 一根都没取到 = 通道问题，本轮必须重试；已经够深 = 不需要再记。
        kept = _settled_failures(
            {'600000': {'attempts': 5, 'date': '2026-12-04', 'bars': 0},
             '600001': {'attempts': 5, 'date': '2026-12-04',
                        'bars': MIN_HISTORY_SESSIONS},
             '600002': {'attempts': 5, 'date': '2026-12-04', 'bars': 12}},
            self.today)
        self.assertEqual(sorted(kept), ['600002'])

    def test_drops_stale_records(self):
        stale = (self.today - pd.Timedelta(days=ATTEMPTED_STALE_DAYS + 1)).isoformat()
        fresh = (self.today - pd.Timedelta(days=ATTEMPTED_STALE_DAYS)).isoformat()
        kept = _settled_failures(
            {'600000': {'attempts': 3, 'date': stale, 'bars': 20},
             '600001': {'attempts': 3, 'date': fresh, 'bars': 20}},
            self.today)
        self.assertEqual(sorted(kept), ['600001'])

    def test_merge_accumulates_attempts_for_same_day(self):
        first = _merge_failures({}, {'600000': 20}, self.today)
        second = _merge_failures(first, {'600000': 20}, self.today)
        self.assertEqual(first['600000']['attempts'], 1)
        self.assertEqual(second['600000']['attempts'], 2)
        self.assertEqual(second['600000']['date'], '2026-12-04')

    def test_settles_only_after_repeated_short_fetches(self):
        once = _merge_failures({}, {'600000': 20}, self.today)
        self.assertEqual(_settled_codes(once), set())
        for _ in range(FAILED_ATTEMPTS_TO_SETTLE - 1):
            once = _merge_failures(once, {'600000': 20}, self.today)
        self.assertEqual(_settled_codes(once), {'600000'})
        # 取到过数据但根数是 0 的，不管失败多少次都不落定。
        never = {'600000': {'attempts': 99, 'date': '2026-12-04', 'bars': 0}}
        self.assertEqual(_settled_codes(never), set())

    def test_settled_count_adds_deep_and_settled(self):
        frames = {'600000': pd.DataFrame({'date': pd.bdate_range(end='2026-12-04',
                                                                periods=60)})}
        attempted = {'600001': {'attempts': 2, 'date': '2026-12-04', 'bars': 30},
                     '600002': {'attempts': 1, 'date': '2026-12-04', 'bars': 30}}
        self.assertEqual(_settled_count(['600000', '600001', '600002'],
                                        frames, attempted), 2)

    def test_prune_keeps_settled_records_beyond_window(self):
        # 落定票的记录要一直留着（settled 集合只存在这张表里），没落定的才按窗口丢。
        old = (self.today - pd.Timedelta(days=30)).isoformat()
        kept = _prune_settled(
            {'600000': {'attempts': FAILED_ATTEMPTS_TO_SETTLE, 'date': old, 'bars': 30},
             '600001': {'attempts': 1, 'date': old, 'bars': 30},
             '600002': {'attempts': 1, 'date': self.today.isoformat(), 'bars': 0}},
            self.today)
        self.assertEqual(sorted(kept), ['600000', '600002'])

    def test_carry_merges_without_double_counting(self):
        # 两份已经算好的失败表只是并集：次数取大的，绝不累加（累加会把票提前判死）。
        merged = _carry_failures(
            {'600000': {'attempts': 1, 'date': '2026-12-03', 'bars': 55,
                        'channel_ok': True}},
            {'600000': {'attempts': 2, 'date': '2026-12-04', 'bars': 59,
                        'channel_ok': True},
             '600001': {'attempts': 1, 'date': '2026-12-04', 'bars': 40,
                        'channel_ok': True}})
        self.assertEqual(sorted(merged), ['600000', '600001'])
        self.assertEqual(merged['600000']['attempts'], 2)
        self.assertEqual(merged['600000']['bars'], 59)


class SettleBatchingTests(unittest.TestCase):
    """落定之后：游标必须越过它们，否则每批都在同一小撮代码上打转。"""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.path = Path(self._directory.name) / 'bars.db'
        self.sessions = session_strings()
        self.required = date.fromisoformat(self.sessions[-1])
        self.codes = ['600000', '600001', '600002', '600003']

    def _warm(self, **kwargs):
        with patch('core.trading_calendar.trading_days',
                   return_value=self.sessions):
            return warm_bulk_cache(
                self.path, self.codes, self.required, datetime(2026, 11, 10, 16),
                bootstrap_sessions=MIN_HISTORY_SESSIONS,
                fetch_days=short_fetch(), fetch_codes=kwargs.pop(
                    'fetch_codes', short_fetch()),
                batch_size=2, **kwargs)

    def test_short_history_batch_is_not_a_hard_failure(self):
        # 只给 30 根时旧实现会抛「可写日线快照覆盖不足」，冷启动直接失败；
        # 现在它是一批「取到过数据但不够深」的票，先记一次失败、照常写入。
        result = self._warm()
        self.assertEqual(result['status'], 'written')
        self.assertEqual(result['written'], 2)
        self.assertEqual(result['settled'], 0)
        self.assertEqual(sorted(result['failed_codes']), self.codes[:2])
        self.assertEqual(result['failed_codes']['600000']['attempts'], 1)

    def test_next_batch_offset_skips_settled_codes(self):
        attempted = {code: {'attempts': FAILED_ATTEMPTS_TO_SETTLE,
                            'date': self.required.isoformat(), 'bars': 30}
                     for code in self.codes[:2]}
        self.assertEqual(
            next_batch_offset(self.path, self.codes, self.required,
                              datetime(2026, 11, 10, 16), attempted=attempted), 2)
        # 没有 attempted 时仍按老口径（第一只不够深的）回头补，保持向后兼容。
        self.assertEqual(
            next_batch_offset(self.path, self.codes, self.required,
                              datetime(2026, 11, 10, 16)), 0)


class SettleReceiptTests(unittest.TestCase):
    """main() 层：落定的票算进完成度，第二次跑就能写出 success=true。"""

    def _run(self, directory, args, fetch, now=None):
        # 每次跑都换一个 retrieved_at：append_snapshots 对同 (code, required_date,
        # retrieved_at) 的重复写入会抛「日线快照采集时间冲突」，这是它的防重语义。
        db = Path(directory) / 'bars.db'
        receipt = Path(directory) / 'v5_kline_prewarm.json'
        with patch('core.trading_calendar.trading_days',
                   return_value=session_strings()), \
             patch('core.trading_calendar.beijing_now',
                   return_value=now or datetime(2026, 11, 11, 16, 0)), \
             patch('core.data_engine.DataEngine', return_value=object()), \
             patch('core.trading_calendar.is_trading_day_readonly',
                   return_value=True), \
             patch('core.trading_calendar.last_trading_day_readonly',
                   return_value=date(2026, 11, 9)), \
             patch('scripts.prewarm_v5_kline.fetch_baostock_code_history', fetch):
            code = main(['--db', str(db), '--receipt', str(receipt),
                         '--required-date', '2026-11-10'] + list(args))
        return code, json.loads(receipt.read_text(encoding='utf-8'))

    def test_second_run_settles_short_history_and_reports_success(self):
        args = ['--batch-size', '2', '--codes', '600000,600001']
        fetch = lambda days, wanted, workers=1: short_fetch(bars=30)(days, wanted)
        with tempfile.TemporaryDirectory() as directory:
            first, saved = self._run(directory, args, fetch)
            self.assertEqual(first, 1)
            self.assertEqual(saved['status'], 'partial')
            self.assertEqual(saved['progress']['remaining_codes'], 2)
            self.assertEqual(saved['settled'], 0)
            self.assertEqual(saved['failed_codes']['600000']['attempts'], 1)

            second, saved = self._run(directory, args, fetch,
                                      now=datetime(2026, 11, 11, 16, 30))
            self.assertEqual(second, 0)
            self.assertTrue(saved['success'])
            self.assertFalse(saved['partial'])
            self.assertEqual(saved['settled'], 2)
            self.assertEqual(saved['progress']['remaining_codes'], 0)
            self.assertEqual(saved['failed_codes']['600000']['attempts'], 2)

    def test_all_empty_batch_is_never_settled(self):
        """整批一根都没返回 = 通道故障，一票都不能判死，跑多少轮都一样。"""
        args = ['--batch-size', '2', '--codes', '600000,600001']
        fetch = lambda days, wanted, workers=1: short_fetch(
            bars=30, empty=('600000', '600001'))(days, wanted)
        with tempfile.TemporaryDirectory() as directory:
            for round_no in range(FAILED_ATTEMPTS_TO_SETTLE + 1):
                code, saved = self._run(
                    directory, args, fetch,
                    now=datetime(2026, 11, 11, 16, 0) + pd.Timedelta(minutes=30 * round_no))
            self.assertEqual(code, 1)
            self.assertFalse(saved['success'])
            self.assertEqual(sorted(saved['failed_codes']), ['600000', '600001'])
            self.assertFalse(saved['failed_codes']['600000']['channel_ok'])
            # 通道故障那几轮不累计进「连续失败」：下一次读回执时这类记录会被
            # 丢掉，所以 attempts 恒为 1。等通道恢复、这只票还是一根都没有时
            # 才从头数两次 —— 这正是「一次抖动不能把票判死」的落点。
            self.assertEqual(saved['failed_codes']['600000']['attempts'], 1)
            # 硬失败路径没有 progress（异常在返回前抛出），但累计失败表必须落盘，
            # 否则下一轮又从零开始数。
            self.assertEqual(saved['settled'], 0)

    def test_settled_survives_repeated_already_ready_runs(self):
        """落定之后回执连写几次 already_ready，settled 都不许往下掉。

        旧实现每次早退都把 failed_codes 写成空表，下一轮 settled 归零、offset 退回
        起点，于是一边宣布「已就绪」一边又把同一批票重新拉一遍（2026-12-06 实测
        settled 86 -> 0）。
        """
        args = ['--batch-size', '2', '--codes', '600000,600001']
        fetch = lambda days, wanted, workers=1: short_fetch(bars=30)(days, wanted)
        with tempfile.TemporaryDirectory() as directory:
            self._run(directory, args, fetch)
            code, saved = self._run(directory, args, fetch,
                                    now=datetime(2026, 11, 11, 16, 30))
            self.assertEqual(code, 0)
            self.assertEqual(saved['settled'], 2)
            for minute in (17 * 60, 18 * 60, 19 * 60):
                code, saved = self._run(
                    directory, args, fetch,
                    now=datetime(2026, 11, 11) + pd.Timedelta(minutes=minute))
                self.assertEqual(code, 0)
                self.assertTrue(saved['success'])
                self.assertEqual(saved['settled'], 2)
                self.assertEqual(sorted(saved['failed_codes']),
                                 ['600000', '600001'])

    def test_hard_failure_keeps_previous_ledger(self):
        """通道整段崩掉（异常里没有 failed_codes）也不能把上一轮的表冲掉。"""
        args = ['--batch-size', '2', '--codes', '600000,600001']
        good = lambda days, wanted, workers=1: short_fetch(bars=30)(days, wanted)

        def broken(days, wanted, workers=1):
            raise RuntimeError('BaoStock 不可用')

        with tempfile.TemporaryDirectory() as directory:
            self._run(directory, args, good)
            code, saved = self._run(directory, args, broken,
                                    now=datetime(2026, 11, 11, 16, 30))
            self.assertEqual(code, 1)
            self.assertEqual(saved['status'], 'failed')
            self.assertEqual(saved['failed_codes']['600000']['attempts'], 1)


if __name__ == '__main__':
    unittest.main()
