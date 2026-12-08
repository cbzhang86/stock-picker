"""盘后日线预热回执与 60 日深度的回归测试。

覆盖三件事：跑完必须写出 JSON 回执（成功和失败都要），每只票至少 60 个
交易日的历史深度校验必须真实生效，以及守护进程在首选库缺失时回落到旧库。
"""
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from core.v5_kline_cache import append_snapshots
from scripts.prewarm_v5_kline import (DRY_RUN_RECEIPT_NAME, MIN_HISTORY_SESSIONS,
                                      _next_attempts, history_deep_enough,
                                      history_depth, main, warm_bulk_cache,
                                      write_receipt)


def session_strings(periods=70, end='2026-11-10'):
    """生成连续工作日字符串，充当被 patch 的交易日历。"""
    return [item.date().isoformat() for item in
            pd.bdate_range(end=end, periods=periods)]


def bar_rows(days, price=10.0):
    """构造一整段日线行，字段与 BaoStock 解析结果保持一致。"""
    return [{'date': day.isoformat(), 'open': price, 'high': price + 1,
             'low': price - 1, 'close': price, 'volume': 1000.0,
             'amount': 10000.0, 'preclose': price} for day in days]


def fake_fetch(record=None, skip=()):
    """假的抓取函数：按请求的交易日整段返回，绝不联网。"""
    def fetch(days, wanted):
        if record is not None:
            record.append(list(days))
        days = [day for day in days]
        return ({code: bar_rows(days) for code in wanted if code not in skip},
                {day.isoformat(): len(wanted) for day in days})
    return fetch


def fixed_now():
    """固定到盘后，避免 14:45-15:00 的禁跑窗口让测试随机失败。"""
    return datetime(2026, 11, 11, 16, 0)


class PrewarmReceiptTests(unittest.TestCase):
    def test_history_depth_requires_sixty_sessions(self):
        sessions = pd.to_datetime(session_strings(periods=60))
        short = pd.DataFrame({'date': sessions[:59], 'amount': 1000.0,
                              'preclose': 10.0})
        full = pd.DataFrame({'date': sessions, 'amount': 1000.0,
                             'preclose': 10.0})
        self.assertEqual(MIN_HISTORY_SESSIONS, 60)
        self.assertEqual(history_depth(short), 59)
        self.assertFalse(history_deep_enough(short))
        self.assertTrue(history_deep_enough(full))
        self.assertFalse(history_deep_enough(None))

    def test_cold_start_fetches_sixty_sessions_and_writes_cache(self):
        codes = ['000001', '600000']
        sessions = session_strings()
        required = date.fromisoformat(sessions[-1])
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'bars.db'
            with patch('core.trading_calendar.trading_days',
                       return_value=sessions):
                result = warm_bulk_cache(
                    path, codes, required, datetime(2026, 11, 10, 16),
                    fetch_days=fake_fetch(record=calls))
            self.assertTrue(result['cold_start'])
            self.assertEqual(result['sessions_fetched'], 60)
            self.assertEqual(len(calls[0]), 60)
            self.assertEqual(result['fetch_start'], sessions[-60])
            self.assertEqual((result['ready'], result['deep']), (2, 2))
            self.assertEqual(result['bars'], 120)

    def test_incremental_run_keeps_depth_above_sixty(self):
        codes = ['600000']
        sessions = session_strings()
        previous = date.fromisoformat(sessions[-1])
        required = date.fromisoformat(sessions[0]) + timedelta(days=1)
        next_session = (pd.Timestamp(previous) + pd.Timedelta(days=1)).date()
        all_sessions = sessions + [next_session.isoformat()]
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'bars.db'
            with patch('core.trading_calendar.trading_days',
                       return_value=sessions):
                warm_bulk_cache(path, codes, previous,
                                datetime(2026, 11, 10, 16),
                                bootstrap_sessions=60,
                                fetch_days=fake_fetch())
            with patch('core.trading_calendar.trading_days',
                       return_value=all_sessions), \
                 patch('core.trading_calendar.last_trading_day_readonly',
                       return_value=previous):
                result = warm_bulk_cache(
                    path, codes, next_session, datetime(2026, 11, 11, 16),
                    fetch_days=fake_fetch(record=calls))
            self.assertFalse(result['cold_start'])
            self.assertEqual(result['sessions_fetched'], 1)
            self.assertEqual(len(calls[0]), 1)
            self.assertEqual(result['deep'], 1)
            self.assertGreaterEqual(result['bars'], 60)
            self.assertNotEqual(required, next_session)

    def test_success_path_writes_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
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
                 patch('scripts.prewarm_v5_kline.fetch_baostock_market_days',
                       fake_fetch()), \
                 patch('scripts.prewarm_v5_kline.fetch_baostock_code_history',
                       lambda days, wanted, workers=1: fake_fetch()(days, wanted)):
                code = main(['--db', str(Path(directory) / 'bars.db'),
                             '--receipt', str(receipt),
                             '--required-date', '2026-11-10',
                             '--codes', '600000,000001'])
            self.assertEqual(code, 0)
            saved = json.loads(receipt.read_text(encoding='utf-8'))
            self.assertTrue(saved['success'])
            self.assertEqual(saved['date'], '2026-11-10')
            self.assertEqual(saved['codes'], 2)
            self.assertEqual(saved['bars'], 120)
            self.assertEqual(saved['sources'], ['baostock'])
            self.assertEqual(saved['errors'], [])
            self.assertEqual(saved['status'], 'written')
            self.assertEqual(saved['min_sessions'], MIN_HISTORY_SESSIONS)
            self.assertEqual(saved['attempts'], 1)
            self.assertTrue(saved['started_at'])
            self.assertTrue(saved['finished_at'])
            self.assertGreaterEqual(saved['coverage'], 0.80)
            self.assertGreaterEqual(saved['deep_coverage'], 0.80)

    def test_failure_path_writes_success_false_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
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
                 patch('scripts.prewarm_v5_kline.fetch_baostock_market_days',
                       fake_fetch(skip=('600000',))), \
                 patch('scripts.prewarm_v5_kline.fetch_baostock_code_history',
                       lambda days, wanted, workers=1: fake_fetch(
                           skip=('600000',))(days, wanted)):
                code = main(['--db', str(Path(directory) / 'bars.db'),
                             '--receipt', str(receipt),
                             '--required-date', '2026-11-10',
                             '--codes', '600000'])
            self.assertEqual(code, 1)
            saved = json.loads(receipt.read_text(encoding='utf-8'))
            self.assertFalse(saved['success'])
            self.assertEqual(saved['status'], 'failed')
            self.assertEqual(saved['bars'], 0)
            self.assertEqual(saved['codes'], 1)
            self.assertTrue(saved['errors'])
            self.assertIn('可写日线快照覆盖不足', saved['errors'][0])

    def test_unknown_required_date_fails_loudly_with_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / 'v5_kline_prewarm.json'
            with patch('core.trading_calendar.beijing_now',
                       return_value=fixed_now()), \
                 patch('core.data_engine.DataEngine', return_value=object()), \
                 patch('core.trading_calendar.is_trading_day_readonly',
                       return_value=False):
                code = main(['--db', str(Path(directory) / 'bars.db'),
                             '--receipt', str(receipt),
                             '--required-date', '2026-11-10',
                             '--codes', '600000'])
            self.assertEqual(code, 1)
            saved = json.loads(receipt.read_text(encoding='utf-8'))
            self.assertFalse(saved['success'])
            self.assertEqual(saved['status'], 'failed')
            self.assertIn('最近完整交易日未知', saved['errors'][0])

    def test_dry_run_writes_only_dryrun_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / 'v5_kline_prewarm.json'
            with patch('core.trading_calendar.beijing_now',
                       return_value=fixed_now()), \
                 patch('core.data_engine.DataEngine', return_value=object()), \
                 patch('core.trading_calendar.is_trading_day_readonly',
                       return_value=True), \
                 patch('core.trading_calendar.last_trading_day_readonly',
                       return_value=date(2026, 11, 9)), \
                 patch('scripts.prewarm_v5_kline.fetch_baostock_code_history',
                       lambda days, wanted, workers=1: fake_fetch()(days, wanted)):
                code = main(['--dry-run', '--receipt', str(receipt),
                             '--required-date', '2026-11-10'])
            self.assertEqual(code, 0)
            self.assertFalse(receipt.exists())
            dry = receipt.with_name(DRY_RUN_RECEIPT_NAME)
            saved = json.loads(dry.read_text(encoding='utf-8'))
            self.assertTrue(saved['success'])
            self.assertTrue(saved['dry_run'])
            self.assertIn('v5_kline_dryrun_', saved['db'])
            self.assertEqual(saved['codes'], 5)
            self.assertGreaterEqual(saved['deep_coverage'], 0.80)

    def test_receipt_attempts_increase_within_same_day(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'v5_kline_prewarm.json'
            self.assertEqual(_next_attempts(path, '2026-11-10'), 1)
            write_receipt(path, success=False, required_date='2026-11-10',
                          codes=1, bars=0, started_at='a', finished_at='b',
                          sources=['baostock'], errors=['boom'], status='failed',
                          attempts=1)
            self.assertEqual(_next_attempts(path, '2026-11-10'), 2)
            self.assertEqual(_next_attempts(path, '2026-11-11'), 1)

    def test_daemon_status_falls_back_to_legacy_cache_name(self):
        from scripts.run_v5_scheduler_daemon import _kline_cache_status
        codes = ['600000']
        sessions = session_strings(periods=61)
        frames = {'600000': pd.DataFrame({
            'date': pd.to_datetime(sessions), 'open': 10.0, 'high': 11.0,
            'low': 9.0, 'close': 10.0, 'volume': 1000.0, 'amount': 10000.0,
            'preclose': 10.0})}
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / 'data' / 'cache'
            cache.mkdir(parents=True)
            append_snapshots(cache / 'v5_kline_cache.db', frames,
                             source='baostock',
                             retrieved_at=datetime(2026, 11, 10, 16),
                             required_date=date.fromisoformat(sessions[-1]))
            status = _kline_cache_status(
                Path(directory), datetime(2026, 11, 10, 16),
                {'codes': codes})
            self.assertTrue(status['sufficient'])
            self.assertTrue(str(status['db']).endswith('v5_kline_cache.db'))
            self.assertEqual(status['deep'], 1)


if __name__ == '__main__':
    unittest.main()
