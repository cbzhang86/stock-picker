# -*- coding: utf-8 -*-
"""尾盘前的当日股票池快照（daily_job._ensure_universe_snapshot）的离线单元测试。

2026-12-07 新增：eod_stock_picker 交付前会跑 DataQualityMonitor.universe_provenance_reason，
要求行情带 universe_snapshot_id / universe_observed_at / universe_source / universe_codes，
而这四个属性只在 core.data_engine 读到 universe_v5.db 里「当日且 30 分钟内」的快照时才挂上
（core.v5_universe_cache.read_universe，max_age_seconds=1800）。
2026-11-10 之后再没有一次正式推荐，根因就是没有任何定时任务负责产生这条快照。
"""

import os
import sys
import unittest
from datetime import datetime
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scripts.daily_job as dj  # noqa: E402

NOW = datetime(2026, 12, 7, 14, 46, 0)
SNAPSHOT = {'codes': ['600000'], 'observed_at': NOW, 'source': 'akshare_stock_info_a_code_name',
            'snapshot_id': 'abc123'}


class TestSnapshotReason(unittest.TestCase):

    def test_fresh_snapshot_has_no_reason(self):
        with patch('core.v5_universe_cache.read_universe', lambda path, as_of: SNAPSHOT):
            self.assertEqual(dj._universe_snapshot_reason(NOW), '')

    def test_missing_snapshot_reports_the_window(self):
        with patch('core.v5_universe_cache.read_universe', lambda path, as_of: None):
            reason = dj._universe_snapshot_reason(NOW)
        self.assertIn('缺失', reason)
        self.assertIn('30 分钟', reason)

    def test_unreadable_store_reports_the_error(self):
        def boom(path, as_of):
            raise ValueError('股票池快照不完整')
        with patch('core.v5_universe_cache.read_universe', boom):
            self.assertIn('股票池快照不完整', dj._universe_snapshot_reason(NOW))

    def test_reason_is_checked_against_the_given_clock(self):
        seen = []

        def read(path, as_of):
            seen.append(as_of)
            return SNAPSHOT
        with patch('core.v5_universe_cache.read_universe', read):
            dj._universe_snapshot_reason(NOW)
        self.assertEqual(seen, [NOW])


class TestEnsureSnapshot(unittest.TestCase):

    def test_fresh_snapshot_does_not_run_the_prewarm(self):
        calls = []
        with patch.object(dj, '_universe_snapshot_reason', lambda now=None: ''), \
             patch.object(dj, '_run', lambda *a, **k: calls.append(a) or 0):
            self.assertTrue(dj._ensure_universe_snapshot(NOW))
        self.assertEqual(calls, [])

    def test_missing_snapshot_prewarms_once_with_a_timeout(self):
        calls = []
        reasons = ['当日股票池快照缺失或已超过 30 分钟', '']
        with patch.object(dj, '_universe_snapshot_reason', lambda now=None: reasons.pop(0)), \
             patch.object(dj, '_run', lambda *a, **k: calls.append((a, k)) or 0):
            self.assertTrue(dj._ensure_universe_snapshot(NOW))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0][0], 'prewarm_v5_universe.py')
        self.assertEqual(calls[0][1].get('timeout_s'), dj.UNIVERSE_PREWARM_TIMEOUT_S)

    def test_failed_prewarm_retries_once_then_returns_false(self):
        calls = []
        with patch.object(dj, '_universe_snapshot_reason', lambda now=None: '缺失'), \
             patch.object(dj, '_run', lambda *a, **k: calls.append(a) or 1):
            self.assertFalse(dj._ensure_universe_snapshot(NOW))
        self.assertEqual(len(calls), 2)

    def test_second_attempt_can_still_succeed(self):
        results = [1, 0]
        # 第一次采集失败（退出码 1，不查快照），第二次成功后再查一次快照。
        reasons = ['缺失', '']
        with patch.object(dj, '_universe_snapshot_reason', lambda now=None: reasons.pop(0)), \
             patch.object(dj, '_run', lambda *a, **k: results.pop(0)):
            self.assertTrue(dj._ensure_universe_snapshot(NOW))

    def test_prewarm_that_leaves_no_usable_snapshot_returns_false(self):
        with patch.object(dj, '_universe_snapshot_reason', lambda now=None: '缺失'), \
             patch.object(dj, '_run', lambda *a, **k: 0):
            self.assertFalse(dj._ensure_universe_snapshot(NOW))


class TestEodEntryPoint(unittest.TestCase):

    def test_non_trading_day_stops_before_the_prewarm(self):
        calls = []
        with patch.object(dj, '_beijing_now', lambda: NOW), \
             patch('core.trading_calendar.is_trading_day_readonly', lambda day: False), \
             patch.object(dj, '_ensure_universe_snapshot', lambda now=None: calls.append(now) or True), \
             patch.object(dj, '_run', lambda *a, **k: calls.append(a) or 0):
            self.assertEqual(dj._run_eod(), 1)
        self.assertEqual(calls, [])

    def test_trading_day_prewarms_the_universe_before_the_child_runs(self):
        order = []
        with patch.object(dj, '_beijing_now', lambda: NOW), \
             patch('core.trading_calendar.is_trading_day_readonly', lambda day: True), \
             patch.object(dj, '_ensure_universe_snapshot', lambda now=None: order.append('universe') or True), \
             patch.object(dj, '_precheck_quota', lambda: order.append('quota')), \
             patch.object(dj, '_run', lambda *a, **k: order.append(a[0]) or 1):
            self.assertEqual(dj._run_eod(), 1)
        self.assertEqual(order[:3], ['universe', 'quota', 'eod_stock_picker.py'])


if __name__ == '__main__':
    unittest.main()
