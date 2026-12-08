# -*- coding: utf-8 -*-
"""盘后备料链路的离线单元测试（2026-12-05 新增，2026-12-06 重写）。

盘后这一步只做「回填与备料」，不产出任何清单：
尾盘那一步（14:45–14:56，_run_eod）才产出清单。这里锁三件事：
  1. 日线未补齐 / 覆盖率过低 → 返回 1，且不跑 v5 预热；
  2. v5 预热在日期与覆盖率都达标之后才跑，且失败不改返回码；
  3. 这里不再 import portfolio，也不再调 track_picks、不写清单回执。
"""

import os
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scripts.daily_job as dj  # noqa: E402


def run_afterclose(*, kline_last='2026-12-04', kline_expected='2026-12-04',
                   coverage=0.994, on_run=None, host_briefing=True):
    """跑一次盘后备料，返回 (返回码, 调用顺序, stdout)。

    调用顺序里每一项是脚本名，或 'ledger'（账本结算）、'prewarm'（v5 预热），
    用来断言先后关系。
    """
    order = []

    def fake_run(script, extra_args=None, timeout_s=None, **kwargs):
        order.append(script)
        if on_run is not None:
            return on_run(script)
        return 0

    def fake_prewarm():
        order.append('prewarm')
        return 0

    buf = StringIO()
    with patch.object(dj, '_refresh_kline_cache', lambda: (0, kline_last)), \
         patch.object(dj, '_expected_kline_date', lambda: kline_expected), \
         patch.object(dj, '_kline_coverage', lambda day: coverage), \
         patch.object(dj, '_refresh_v5_prewarm', fake_prewarm), \
         patch.object(dj, '_run', fake_run), \
         redirect_stdout(buf):
        rc = dj._run_after_close_picks(host_briefing=host_briefing)
    return rc, order, buf.getvalue()


class TestKlineGate(unittest.TestCase):

    def test_data_lines_run_before_prewarm(self):
        """2026-12-07 新增：备份 / 估值快照 / 漂移样本必须排在 v5 预热之前。

        这三条数据线此前只跑节假日路径，交易日全部断档（predictions 备份停在
        12-06、valuation_snapshot 与 drift_daily_sample 停在 11-10）。
        """
        rc, order, out = run_afterclose()
        self.assertEqual(rc, 0)
        for name in ('backup_predictions.py', 'snapshot_valuation_daily.py',
                     'seed_drift_samples.py', 'collect_v5_minutes_pool.py'):
            self.assertIn(name, order)
        self.assertEqual(order[-1], 'prewarm')
        self.assertLess(order.index('backup_predictions.py'), order.index('prewarm'))

    def test_stale_kline_fails_and_skips_prewarm(self):
        rc, order, out = run_afterclose(kline_last='2026-11-27', kline_expected='2026-12-04')
        self.assertEqual(rc, 1)
        self.assertNotIn('prewarm', order)
        self.assertIn('日线未补齐', out)

    def test_missing_kline_date_still_runs_the_other_lines_but_fails(self):
        """库为空/读不到时两道闸门会同时短路，2026-12-08 前会静默放行。

        现在的口径：其余数据线照常执行（备份、估值、分钟线本身仍有价值），
        但这一次备料必须判成未完成 —— 否则明天 14:46 拿空库选股而没人知道。
        """
        rc, order, out = run_afterclose(kline_last='', kline_expected='2026-12-04',
                                        coverage=None)
        self.assertEqual(rc, 1)
        self.assertIn('prewarm', order)
        self.assertIn('无法验证', out)
        self.assertIn('prewarm', order)

    def test_low_coverage_fails_and_skips_prewarm(self):
        """日期到了但截面是残的（预取被杀）→ 判备料失败。"""
        rc, order, out = run_afterclose(coverage=0.35)
        self.assertEqual(rc, 1)
        self.assertNotIn('prewarm', order)
        self.assertIn('覆盖率过低', out)

    def test_normal_coverage_passes(self):
        rc, order, _out = run_afterclose(coverage=0.994)
        self.assertEqual(rc, 0)
        self.assertIn('prewarm', order)


class TestOrdering(unittest.TestCase):

    def test_prewarm_runs_last(self):
        rc, order, _out = run_afterclose()
        self.assertEqual(rc, 0)
        self.assertEqual(order[-1], 'prewarm')


class TestNoPicksAnyMore(unittest.TestCase):

    def test_no_pick_scripts_are_run(self):
        """盘后不再产出清单：这里一个选股/对账脚本都不该被调起来。"""
        _rc, order, _out = run_afterclose()
        for name in ('track_picks.py', 'after_close_picks.py',
                     'eod_stock_picker.py', 'tail_pick.py'):
            self.assertNotIn(name, order)

    def test_output_says_backfill_not_picks(self):
        _rc, _order, out = run_afterclose()
        self.assertIn('盘后回填与备料', out)
        self.assertNotIn('盘后选股清单', out)


class TestV5PrewarmFailure(unittest.TestCase):

    def test_prewarm_failure_does_not_fail_backfill(self):
        # 数据积累类任务失败只 warning：快照落后一天不该把备料判成失败。
        rc, order, _out = run_afterclose(
            on_run=lambda s: 1 if s == 'prewarm_v5_kline.py' else 0)
        self.assertEqual(rc, 0)
        self.assertIn('prewarm', order)


class TestV5PrewarmSwitch(unittest.TestCase):

    def test_switch_off_skips_prewarm(self):
        def flag(key, default=True):
            return False if key == 'afterclose_v5_prewarm' else default

        order = []

        def fake_run(script, extra_args=None, timeout_s=None, **kwargs):
            order.append(script)
            return 0

        with patch.object(dj, '_refresh_kline_cache', lambda: (0, '2026-12-04')), \
             patch.object(dj, '_expected_kline_date', lambda: '2026-12-04'), \
             patch.object(dj, '_kline_coverage', lambda day: 0.994), \
             patch.object(dj, '_maintenance_flag', flag), \
             patch.object(dj, '_run', fake_run), \
             redirect_stdout(StringIO()):
            rc = dj._run_after_close_picks(host_briefing=True)
        self.assertEqual(rc, 0)
        self.assertNotIn('prewarm_v5_kline.py', order)


if __name__ == '__main__':
    unittest.main()
