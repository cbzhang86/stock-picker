# -*- coding: utf-8 -*-
"""scripts/daily_job.py 调度接线的离线单元测试（2026-12-05 新增，2026-12-06 复原 eod）。

不联网、不跑子进程：把（短线主链 _run_eod / 盘后回填 _run_after_close_picks）
两条链路都打桩，只验证调度判断本身。
交易日 auto 的主链是 eod；尾盘单票那条旁路已于 2026-12-07 整条下线（--time-mode tail 不再存在）。
"""

import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scripts.daily_job as dj  # noqa: E402


def call_main(argv, *, now, trading_day=True, eod_rc=0, ac_rc=0):
    # LOG_DIR 必须指到临时目录：`_run` 的日志头用的是被 patch 的 `_beijing_now()`，
    # 2026-12-06 就是因为这里没打桩，节假日用例把假时间戳（15:20:00）写进了
    # data/logs/daily_job_20261206.log 45 行，事后查了很久「未来的时间戳」。
    log_dir = tempfile.mkdtemp(prefix='daily_job_test_logs_')
    calls = []

    def fake_eod(**kwargs):
        calls.append('eod')
        return eod_rc

    def fake_ac(**kwargs):
        calls.append('afterclose')
        return ac_rc

    def fake_run(script, extra_args=None, timeout_s=None, **kwargs):
        calls.append('run:' + script)
        return 0

    with patch.object(dj, 'LOG_DIR', log_dir), \
         patch.object(dj, 'RUN_STATE_DIR', log_dir), \
         patch.object(dj, '_prune_logs', lambda: None), \
         patch.object(dj, '_run', fake_run), \
         patch.object(dj, '_precheck_quota', lambda: None), \
         patch.object(dj, '_run_eod', fake_eod), \
         patch.object(dj, '_run_after_close_picks', fake_ac), \
         patch('core.trading_calendar.beijing_now', return_value=now), \
         patch('core.trading_calendar.is_trading_day_readonly', return_value=trading_day), \
         patch.dict(os.environ, {'ASHAREHUB_API_KEY': 'test'}), \
         patch.object(sys, 'argv', ['daily_job.py'] + list(argv)), \
         redirect_stdout(StringIO()):
        rc = dj.main()
    return rc, calls


class TestAfterCloseDue(unittest.TestCase):

    def test_before_1505_is_not_due(self):
        self.assertFalse(dj._afterclose_due(datetime(2026, 12, 4, 15, 4)))
        self.assertFalse(dj._afterclose_due(datetime(2026, 12, 4, 14, 50)))

    def test_at_or_after_1505_is_due(self):
        self.assertTrue(dj._afterclose_due(datetime(2026, 12, 4, 15, 5)))
        self.assertTrue(dj._afterclose_due(datetime(2026, 12, 4, 20, 0)))


class TestAutoDispatch(unittest.TestCase):

    def test_trading_day_runs_the_eod_chain_first(self):
        # 交易日的 auto 走短线链路（eod_stock_picker.py）：正式推荐、predictions
        # 落库、drift 采样、run_context 都只在这个入口里发生。
        rc, calls = call_main(['--time-mode', 'auto'],
                              now=datetime(2026, 12, 4, 14, 50))
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ['eod'])

    def test_eod_failure_is_the_exit_code_of_the_day(self):
        rc, calls = call_main(['--time-mode', 'auto'],
                              now=datetime(2026, 12, 4, 14, 50), eod_rc=1)
        self.assertEqual(rc, 1)
        self.assertEqual(calls, ['eod'])

    def test_after_1505_runs_eod_then_the_backfill(self):
        rc, calls = call_main(['--time-mode', 'auto'],
                              now=datetime(2026, 12, 4, 15, 20))
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ['eod', 'afterclose'])

    def test_backfill_failure_keeps_its_exit_code(self):
        rc, calls = call_main(['--time-mode', 'auto'],
                              now=datetime(2026, 12, 4, 15, 20), ac_rc=1)
        self.assertEqual(rc, 1)
        self.assertEqual(calls, ['eod', 'afterclose'])

    def test_holiday_never_runs_afterclose(self):
        # 节假日走预取分支（_run 已打桩），关键断言是两条选股链路都不碰
        rc, calls = call_main(['--time-mode', 'auto'],
                              now=datetime(2026, 12, 6, 15, 20), trading_day=False)
        self.assertNotIn('eod', calls)
        self.assertNotIn('afterclose', calls)


class TestExplicitMode(unittest.TestCase):

    def test_afterclose_mode_before_1505_refuses(self):
        rc, calls = call_main(['--time-mode', 'afterclose'],
                              now=datetime(2026, 12, 4, 15, 0))
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [])

    def test_afterclose_mode_after_1505_runs_only_picks(self):
        rc, calls = call_main(['--time-mode', 'afterclose'],
                              now=datetime(2026, 12, 4, 16, 30))
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ['afterclose'])

    def test_afterclose_mode_holiday_skips_picks(self):
        # 定时任务按 MO-FR 触发，节假日会照常醒来；此时绝不能把上一交易日的
        # 清单原样再交付一遍（data_stale_days 会是 0，看不出是旧的）。
        rc, calls = call_main(['--time-mode', 'afterclose'],
                              now=datetime(2026, 12, 5, 16, 30),
                              trading_day=False)
        self.assertEqual(rc, 0)
        # 2026-12-07 起：非交易日不再整段跳过，而是只补一次 V5 日线快照
        # （15:30 预热永远早于 19:00 的 baostock 发布时刻，当天桶只能夜间补）。
        # 关键是「不跑选股链路」，预热的补跑是幂等且廉价的。
        self.assertEqual(calls, ['run:prewarm_v5_kline.py'])

    def test_afterclose_mode_calendar_unavailable_refuses(self):
        # 日历拿不到时不猜：宁可当天不出清单，也不能在节假日把旧名单当新名单。
        rc, calls = call_main(['--time-mode', 'afterclose'],
                              now=datetime(2026, 12, 4, 16, 30),
                              trading_day=None)
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [])

    def test_nightly_mode_before_1900_refuses(self):
        rc, calls = call_main(['--time-mode', 'nightly'],
                              now=datetime(2026, 12, 7, 18, 30))
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [])

    def test_nightly_mode_on_holiday_does_nothing(self):
        rc, calls = call_main(['--time-mode', 'nightly'],
                              now=datetime(2026, 12, 5, 19, 10),
                              trading_day=False)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])

    def test_nightly_mode_runs_prewarm_and_valuation(self):
        # 19:00 之后补当天 V5 日线快照 + 估值快照。这两步是次日 14:46 能出结果
        # 的前提：缺当天桶 → get_kline(cache_only) 全空 → 成交额覆盖 0/N → 熔断。
        rc, calls = call_main(['--time-mode', 'nightly'],
                              now=datetime(2026, 12, 7, 19, 10))
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ['run:prewarm_v5_kline.py', 'run:snapshot_valuation_daily.py'])

    def test_eod_mode_never_runs_afterclose(self):
        rc, calls = call_main(['--time-mode', 'eod'],
                              now=datetime(2026, 12, 4, 16, 30))
        self.assertEqual(calls, ['eod'])


if __name__ == '__main__':
    unittest.main()
