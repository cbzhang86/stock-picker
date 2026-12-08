# -*- coding: utf-8 -*-
"""盘后链路日线补齐（daily_job._refresh_kline_cache / _kline_coverage）的离线单元测试。

2026-12-05 新增：kline_cache 平时只在周日刷新，盘后选股却只吃它的完整日线，
所以每次盘后决策前必须先补齐；补不齐宁可不产出清单。

2026-12-06 补覆盖率：日期达标不等于截面完整 —— 全市场预取跑到一半被杀时，库里
既有今天、也有几千只票缺今天，MAX(date) 照样等于今天。
"""

import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scripts.daily_job as dj  # noqa: E402

COV = "             patch.object(dj, '_kline_coverage', lambda day: 0.994), \\"


class TestExpectedDate(unittest.TestCase):

    def test_uses_last_trading_day(self):
        with patch.object(dj, '_beijing_now', lambda: __import__('datetime').datetime(2026, 12, 6, 16, 0)):
            # 2026-12-06 是周日 → 应覆盖到上一个交易日
            self.assertEqual(dj._expected_kline_date(), '2026-12-04')

    def test_falls_back_to_today_when_calendar_broken(self):
        broken = patch('core.trading_calendar.last_trading_day', side_effect=RuntimeError('boom'))
        with patch.object(dj, '_beijing_now', lambda: __import__('datetime').datetime(2026, 12, 4, 16, 0)), broken:
            self.assertEqual(dj._expected_kline_date(), '2026-12-04')


class TestRefreshKlineCache(unittest.TestCase):

    def test_switch_off_skips_run(self):
        calls = []
        with patch.object(dj, '_maintenance_flag', lambda key, default=True: False), \
             patch.object(dj, '_run', lambda *a, **k: calls.append(a) or 0), \
             patch.object(dj, '_kline_last_date', lambda: '2026-12-04'), \
             patch.object(dj, '_kline_coverage', lambda day: 0.994):
            rc, last = dj._refresh_kline_cache()
        self.assertEqual((rc, last), (0, '2026-12-04'))
        self.assertEqual(calls, [])

    def test_switch_on_runs_update_script(self):
        seen = {}

        def fake_run(script, extra_args=None, timeout_s=None, **kwargs):
            seen['script'] = script
            seen['timeout'] = timeout_s
            return 0

        with patch.object(dj, '_maintenance_flag', lambda key, default=True: True), \
             patch.object(dj, '_run', fake_run), \
             patch.object(dj, '_kline_last_date', lambda: '2026-12-04'), \
             patch.object(dj, '_expected_kline_date', lambda: '2026-12-04'), \
             patch.object(dj, '_kline_coverage', lambda day: 0.994):
            rc, last = dj._refresh_kline_cache()
        self.assertEqual(rc, 0)
        self.assertEqual(last, '2026-12-04')
        self.assertEqual(seen['script'], 'update_kline_daily.py')
        self.assertEqual(seen['timeout'], dj.KLINE_UPDATE_TIMEOUT_S)

    def test_update_failure_still_reports_last_date(self):
        with patch.object(dj, '_maintenance_flag', lambda key, default=True: True), \
             patch.object(dj, '_run', lambda *a, **k: 1), \
             patch.object(dj, '_kline_last_date', lambda: '2026-11-27'), \
             patch.object(dj, '_sync_kline_until', lambda expected, **k: (1, '2026-11-27', False)), \
             patch.object(dj, '_expected_kline_date', lambda: '2026-12-04'), \
             patch.object(dj, '_kline_coverage', lambda day: 0.994):
            rc, last = dj._refresh_kline_cache()
        self.assertEqual((rc, last), (1, '2026-11-27'))


class TestKlineLastDate(unittest.TestCase):

    def test_missing_db_returns_empty(self):
        with patch.object(dj, '_kline_db_path', lambda: os.path.join(dj.PROJECT_ROOT, 'data', 'cache', '__nope__.db')):
            self.assertEqual(dj._kline_last_date(), '')


class TestRefreshReceipt(unittest.TestCase):
    """补齐之后必须把「补到哪一天」写进回执，否则事后无法判断清单基于哪天日线。"""

    def test_receipt_carries_kline_dates(self):
        receipt = {}
        with patch.object(dj, '_maintenance_flag', lambda key, default=True: True), \
             patch.object(dj, '_run', lambda *a, **k: 0), \
             patch.object(dj, '_kline_last_date', lambda: '2026-12-04'), \
             patch.object(dj, '_expected_kline_date', lambda: '2026-12-04'), \
             patch.object(dj, '_kline_coverage', lambda day: 0.994):
            rc, last = dj._refresh_kline_cache()
        receipt['kline_last_date'] = last
        self.assertEqual(receipt['kline_last_date'], '2026-12-04')
        self.assertEqual(rc, 0)

    def test_stale_date_is_what_blocks(self):
        """补齐脚本退出码为 0 但日期仍落后时必须照样拦下（回执写失败不该放行陈旧日线）。"""
        with patch.object(dj, '_maintenance_flag', lambda key, default=True: True), \
             patch.object(dj, '_run', lambda *a, **k: 0), \
             patch.object(dj, '_kline_last_date', lambda: '2026-12-03'), \
             patch.object(dj, '_sync_kline_until', lambda expected, **k: (0, '2026-12-03', False)), \
             patch.object(dj, '_expected_kline_date', lambda: '2026-12-04'), \
             patch.object(dj, '_kline_coverage', lambda day: 0.994):
            rc, last = dj._refresh_kline_cache()
        self.assertEqual(rc, 0)
        self.assertLess(last, '2026-12-04')


class TestKlineCoverage(unittest.TestCase):
    """日期达标不等于截面完整：预取被杀时库里既有今天、也有几千只票缺今天。"""

    def test_missing_db_returns_none(self):
        with patch.object(dj, '_kline_db_path',
                          lambda: os.path.join(dj.PROJECT_ROOT, 'data', 'cache', '__nope__.db')):
            self.assertIsNone(dj._kline_coverage('2026-12-04'))

    def test_empty_day_returns_none(self):
        self.assertIsNone(dj._kline_coverage(''))

    def test_coverage_floor_constant(self):
        self.assertGreater(dj.KLINE_MIN_COVERAGE, 0.5)
        self.assertLess(dj.KLINE_MIN_COVERAGE, 0.99)

    def test_real_db_reports_high_coverage(self):
        # 生产库断言真实覆盖率：正常日 99.3%~99.6%。只要求落在合理区间，
        # 避免把某一天的具体行数钉进测试。库不存在时跳过。
        db = dj._kline_db_path()
        if not os.path.exists(db):
            self.skipTest('生产库不存在')
        cov = dj._kline_coverage(dj._kline_last_date())
        if cov is None:
            self.skipTest('读不到覆盖率')
        self.assertGreater(cov, 0.9)
        self.assertLessEqual(cov, 1.0)

class TestSyncKlineUntil(unittest.TestCase):
    """15:30 那一刻新浪当天那根还没落盘是常态：闸门要能重补等到落库，等不到照实报。

    绝不 assert 真实耗时：全部用 timeout_s=0.0x、interval_s=0.001 的短参跑，
    靠「补齐脚本被调用了几次」「日期取了几次」证明行为。
    """

    def test_returns_immediately_when_already_current(self):
        calls = []
        with patch.object(dj, '_kline_last_date', lambda: '2026-12-04'):
            rc, last, landed = dj._sync_kline_until(
                '2026-12-04', timeout_s=5, interval_s=0.001,
                fetch=lambda: calls.append(1) or 0)
        self.assertEqual((rc, last, landed), (0, '2026-12-04', True))
        self.assertEqual(calls, [])

    def test_refetches_until_the_day_lands(self):
        """光轮询 SELECT MAX(date) 是空转：每轮必须重跑补齐脚本，否则永远等不到。"""
        fetches = []
        state = {'last': '2026-12-03'}

        def fake_fetch():
            fetches.append(len(fetches) + 1)
            if len(fetches) >= 2:
                state['last'] = '2026-12-04'
            return 0

        with patch.object(dj, '_kline_last_date', lambda: state['last']):
            rc, last, landed = dj._sync_kline_until(
                '2026-12-04', timeout_s=5, interval_s=0.001, fetch=fake_fetch)
        self.assertEqual((rc, last, landed), (0, '2026-12-04', True))
        self.assertEqual(fetches, [1, 2])

    def test_reports_last_round_exit_code(self):
        """最后一轮的退出码要原样交回去：静默吞掉就分不清「没落盘」和「脚本坏了」。"""
        with patch.object(dj, '_kline_last_date', lambda: '2026-12-03'):
            rc, last, landed = dj._sync_kline_until(
                '2026-12-04', timeout_s=0.05, interval_s=0.001, fetch=lambda: 1)
        self.assertEqual(rc, 1)
        self.assertEqual(last, '2026-12-03')
        self.assertFalse(landed)

    def test_gives_up_after_timeout(self):
        fetches = []
        with patch.object(dj, '_kline_last_date', lambda: '2026-12-03'):
            rc, last, landed = dj._sync_kline_until(
                '2026-12-04', timeout_s=0.02, interval_s=0.001,
                fetch=lambda: fetches.append(1) or 0)
        self.assertEqual((last, landed), ('2026-12-03', False))
        self.assertGreaterEqual(len(fetches), 1)

    def test_empty_db_does_not_spin(self):
        """库里一根日线都没有时立刻返回：这是数据源/路径坏了，不是「等一等就好」。"""
        fetches = []
        with patch.object(dj, '_kline_last_date', lambda: ''):
            rc, last, landed = dj._sync_kline_until(
                '2026-12-04', timeout_s=5, interval_s=0.001,
                fetch=lambda: fetches.append(1) or 0)
        self.assertEqual((rc, last, landed), (0, '', False))
        self.assertEqual(fetches, [])

    def test_each_round_timeout_obeys_the_window(self):
        """单轮补齐最长 1200 秒，必须夹在总窗口里：否则「等 900 秒」会变成 900+1200。"""
        seen = []
        state = {'last': '2026-12-03'}

        def fake_run(script, extra_args=None, timeout_s=None, **kwargs):
            seen.append(timeout_s)
            state['last'] = '2026-12-04'
            return 0

        with patch.object(dj, '_run', fake_run), \
             patch.object(dj, '_kline_last_date', lambda: state['last']):
            dj._sync_kline_until('2026-12-04', timeout_s=5000, interval_s=0.001)
        self.assertEqual(seen, [dj.KLINE_UPDATE_TIMEOUT_S])  # 窗口比单轮上限大 → 用单轮上限

        seen.clear()
        state['last'] = '2026-12-03'
        with patch.object(dj, '_run', fake_run), \
             patch.object(dj, '_kline_last_date', lambda: state['last']):
            dj._sync_kline_until('2026-12-04', timeout_s=600, interval_s=0.001)
        self.assertTrue(seen and seen[0] <= 600)  # 窗口更小 → 夹到剩余预算

    def test_wait_window_covers_a_real_backfill(self):
        """900 秒窗口要装得下至少一轮真实的补齐（全市场 12 并发实测约 93~100 秒）。"""
        self.assertGreaterEqual(dj.KLINE_SYNC_WAIT_S, 600)
        self.assertLessEqual(dj.KLINE_SYNC_POLL_S, 120)


class TestRefreshSyncsUntilLanded(unittest.TestCase):
    """补齐说成功、日期却停在昨天 → 重补等到当天落库，而不是当场判死。"""

    def test_syncs_when_date_lags(self):
        synced = []

        def fake_sync(expected, **kwargs):
            synced.append(expected)
            return 0, '2026-12-04', True

        calls = []
        with patch.object(dj, '_maintenance_flag', lambda key, default=True: True), \
             patch.object(dj, '_run', lambda *a, **k: calls.append(a) or 0), \
             patch.object(dj, '_sync_kline_until', fake_sync), \
             patch.object(dj, '_kline_last_date', lambda: '2026-12-03'), \
             patch.object(dj, '_expected_kline_date', lambda: '2026-12-04'), \
             patch.object(dj, '_kline_coverage', lambda day: 0.994):
            rc, last = dj._refresh_kline_cache()
        self.assertEqual((rc, last), (0, '2026-12-04'))
        self.assertEqual(synced, ['2026-12-04'])
        self.assertEqual(len(calls), 1)  # 首轮在 _refresh_kline_cache 里跑，重补交给 _sync_kline_until

    def test_no_sync_when_date_already_ok(self):
        synced = []
        with patch.object(dj, '_maintenance_flag', lambda key, default=True: True), \
             patch.object(dj, '_run', lambda *a, **k: 0), \
             patch.object(dj, '_sync_kline_until',
                          lambda expected, **k: synced.append(expected) or (0, '2026-12-04', True)), \
             patch.object(dj, '_kline_last_date', lambda: '2026-12-04'), \
             patch.object(dj, '_expected_kline_date', lambda: '2026-12-04'), \
             patch.object(dj, '_kline_coverage', lambda day: 0.994):
            rc, last = dj._refresh_kline_cache()
        self.assertEqual((rc, last), (0, '2026-12-04'))
        self.assertEqual(synced, [])

    def test_timeout_keeps_stale_date_for_the_gate(self):
        """等不到当天日线时把陈旧日期原样交回去，由日期闸门拦下（宁缺不错）。"""
        with patch.object(dj, '_maintenance_flag', lambda key, default=True: True), \
             patch.object(dj, '_run', lambda *a, **k: 0), \
             patch.object(dj, '_sync_kline_until', lambda expected, **k: (1, '2026-12-03', False)), \
             patch.object(dj, '_kline_last_date', lambda: '2026-12-03'), \
             patch.object(dj, '_expected_kline_date', lambda: '2026-12-04'), \
             patch.object(dj, '_kline_coverage', lambda day: 0.994):
            rc, last = dj._refresh_kline_cache()
        self.assertEqual((rc, last), (1, '2026-12-03'))


if __name__ == '__main__':
    unittest.main()
