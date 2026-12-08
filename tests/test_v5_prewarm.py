import unittest
import tempfile
import types
import sys
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch
from scripts.prewarm_v5_kline import (_parse_bulk_rows, _parse_code_rows,
                                      factor_history_ready, fetch_current_codes,
                                      fetch_current_roster, prewarm,
                                      warm_bulk_cache)
import pandas as pd


class PrewarmTests(unittest.TestCase):
    def test_current_roster_preserves_excluded_names_before_filtering(self):
        listed = pd.DataFrame([
            {'code': '600000', 'code_name': '浦发银行'},
            {'code': '600001', 'code_name': '*ST示例'},
            {'code': '600002', 'code_name': '退市示例'},
            {'code': '830001', 'code_name': '北交示例'},
        ])
        engine = types.SimpleNamespace(SH_PREFIXES=('600',), SZ_PREFIXES=('000', '300'))
        module = types.SimpleNamespace(stock_info_a_code_name=lambda: listed)
        with patch.dict(sys.modules, {'akshare': module}):
            roster = fetch_current_roster(engine)
        self.assertEqual([row['code'] for row in roster], ['600000', '600001', '600002'])
        self.assertEqual([row['st'] for row in roster], [False, True, False])
        self.assertEqual([row['delisting'] for row in roster], [False, False, True])
        with patch.dict(sys.modules, {'akshare': module}):
            self.assertEqual(fetch_current_codes(engine), ['600000'])

    def test_current_roster_accepts_renamed_columns(self):
        """列名漂移不能让名册全空（2026-12-07 盘前两次采集失败的真实原因）。"""
        listed = pd.DataFrame([
            {'代码': '600000', '名称': '浦发银行'},
            {'代码': '600003', '名称': 'ST示例'},
        ])
        engine = types.SimpleNamespace(SH_PREFIXES=('600',), SZ_PREFIXES=('000', '300'))
        module = types.SimpleNamespace(stock_info_a_code_name=lambda: listed)
        with patch.dict(sys.modules, {'akshare': module}):
            roster = fetch_current_roster(engine)
        self.assertEqual([row['code'] for row in roster], ['600000', '600003'])
        self.assertEqual([row['st'] for row in roster], [False, True])

    def test_current_roster_reports_actual_columns_when_unrecognized(self):
        """列名都认不出时必须把真实列名回显，不能只抛「名册为空」。"""
        listed = pd.DataFrame([{'dm': '600000', 'mc': '浦发银行'}])
        engine = types.SimpleNamespace(SH_PREFIXES=('600',), SZ_PREFIXES=('000', '300'))
        module = types.SimpleNamespace(stock_info_a_code_name=lambda: listed)
        with patch.dict(sys.modules, {'akshare': module}):
            with self.assertRaises(ValueError) as ctx:
                fetch_current_roster(engine)
        self.assertIn('dm', str(ctx.exception))

    def test_ready_requires_actual_complete_turnover(self):
        bars = pd.DataFrame({'amount': [1000.0] * 30,
                             'preclose': [10.0] * 30})
        self.assertTrue(factor_history_ready(bars, 'eastmoney'))
        self.assertTrue(factor_history_ready(bars, 'baostock'))
        self.assertFalse(factor_history_ready(bars, 'sina'))
        bars.loc[29, 'amount'] = None
        self.assertFalse(factor_history_ready(bars, 'eastmoney'))
        bars.loc[29, 'amount'] = 1000.0
        bars.loc[29, 'preclose'] = None
        self.assertFalse(factor_history_ready(bars, 'baostock'))

    def test_stops_at_deadline_and_reports_remaining(self):
        calls = []
        def fetch(code):
            calls.append(code)
            return True
        times = iter([datetime(2026, 11, 10, 14, 39), datetime(2026, 11, 10, 14, 39),
                      datetime(2026, 11, 10, 14, 40), datetime(2026, 11, 10, 14, 40)])
        self.assertEqual(prewarm(['000001', '000002'], fetch, lambda: next(times), workers=1), (1, 0, 1))
        self.assertEqual(calls, ['000001'])

    def test_parses_unadjusted_full_market_rows(self):
        row = ['2026-11-09', 'sh.600000', '10', '11', '9', '10', '9.9',
               '1000', '10000', '3', '1', '1', '1', '10', '1', '2', '3', '0']
        parsed = _parse_bulk_rows([row], date(2026, 11, 9), {'600000'})
        self.assertEqual(parsed['600000']['volume'], 1000.0)
        self.assertEqual(parsed['600000']['amount'], 10000.0)
        self.assertEqual(parsed['600000']['preclose'], 9.9)
        row[9] = '2'
        with self.assertRaisesRegex(ValueError, '复权'):
            _parse_bulk_rows([row], date(2026, 11, 9), {'600000'})

    def test_bulk_skips_suspended_rows_instead_of_failing_batch(self):
        # 2026-12-07 实测：603213/688496/002717 三只停牌票的 volume/amount 是空
        # 字符串，旧解析器 float('') 抛 ValueError 被当成「数值无效」把整批 5219
        # 只一起判失败，当天一条快照都没落盘，次日 14:46 决策全市场拿不到
        # kline_df 直接熔断。停牌行必须跳过，不能连坐整批。
        live = ['2026-12-07', 'sh.600000', '10', '11', '9', '10', '9.9',
                '1000', '10000', '3', '1', '1', '1', '10', '1', '2', '3', '0']
        halted = ['2026-12-07', 'sh.603213', '14.75', '14.75', '14.75', '14.75',
                  '14.75', '', '', '3', '0', '1', '0', '0', '1', '2', '3', '0']
        parsed = _parse_bulk_rows([live, halted], date(2026, 12, 7),
                                  {'600000', '603213'})
        self.assertEqual(sorted(parsed), ['600000'])
        self.assertEqual(parsed['600000']['amount'], 10000.0)

    def test_parses_unadjusted_per_code_rows(self):
        row = ['2026-11-09', 'sh.600000', '10', '11', '9', '10', '9.9',
               '1000', '10000', '3', '1']
        parsed = _parse_code_rows([row], {'2026-11-09'}, '600000')
        self.assertEqual(parsed[0]['amount'], 10000.0)
        self.assertEqual(parsed[0]['preclose'], 9.9)
        row[9] = '2'
        with self.assertRaisesRegex(ValueError, '复权'):
            _parse_code_rows([row], {'2026-11-09'}, '600000')

    def test_bootstrap_then_incremental_cache_without_provider_calls_in_tail(self):
        codes = ['000001', '600000']
        bootstrap_days = list(pd.bdate_range(end='2026-11-09', periods=60))
        session_strings = [item.date().isoformat() for item in bootstrap_days]

        def fake_fetch(days, wanted):
            return ({code: [{'date': day.isoformat(), 'open': 10, 'high': 11,
                             'low': 9, 'close': 10, 'volume': 1000,
                             'amount': 10000, 'preclose': 10} for day in days]
                     for code in wanted},
                    {day.isoformat(): len(wanted) for day in days})

        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'bars.db'
            with patch('core.trading_calendar.trading_days',
                       return_value=session_strings):
                first = warm_bulk_cache(
                    path, codes, date(2026, 11, 9), datetime(2026, 11, 10, 9),
                    bootstrap_sessions=30, fetch_days=fake_fetch)
            self.assertEqual((first['written'], first['ready']), (2, 2))
            self.assertEqual(first['sessions_fetched'], 60)
            self.assertEqual(first['deep'], 2)

            next_day = date(2026, 11, 10)
            all_sessions = session_strings + [next_day.isoformat()]
            with patch('core.trading_calendar.trading_days',
                       return_value=all_sessions), \
                 patch('core.trading_calendar.last_trading_day_readonly',
                       return_value=date(2026, 11, 9)):
                second = warm_bulk_cache(
                    path, codes, next_day, datetime(2026, 11, 10, 16),
                    fetch_days=fake_fetch)
            self.assertEqual((second['written'], second['ready']), (2, 2))
            self.assertEqual(second['sessions_fetched'], 1)

    def test_incremental_run_rebootstraps_real_history_when_old_cache_lacks_preclose(self):
        codes = ['600000']
        sessions = [item.date().isoformat() for item in
                    pd.bdate_range(end='2026-11-10', periods=70)]
        required = date.fromisoformat(sessions[-1])
        previous = date.fromisoformat(sessions[-2])
        calls = []

        def fake_fetch(days, wanted):
            calls.append(list(days))
            return ({code: [{'date': day.isoformat(), 'open': 10, 'high': 11,
                             'low': 9, 'close': 10, 'volume': 1000,
                             'amount': 10000, 'preclose': 10} for day in days]
                     for code in wanted},
                    {day.isoformat(): len(wanted) for day in days})

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'bars.db'
            old = pd.DataFrame({
                'date': pd.to_datetime(sessions[-61:-1]), 'open': 10, 'high': 11,
                'low': 9, 'close': 10, 'volume': 1000, 'amount': 10000,
            })
            from core.v5_kline_cache import append_snapshots
            append_snapshots(path, {'600000': old}, source='baostock',
                             retrieved_at=datetime(2026, 11, 10, 9),
                             required_date=previous)
            with patch('core.trading_calendar.trading_days', return_value=sessions), \
                 patch('core.trading_calendar.last_trading_day_readonly',
                       return_value=previous):
                result = warm_bulk_cache(
                    path, codes, required, datetime(2026, 11, 10, 16),
                    fetch_days=fake_fetch)
            self.assertEqual(result['sessions_fetched'], 60)
            self.assertEqual(len(calls[0]), 60)
            self.assertEqual(result['ready'], 1)
            self.assertEqual(result['deep'], 1)
            self.assertTrue(result['cold_start'])

    def test_baostock_symbol_prefixes_match_data_engine(self):
        # 2026-12-08 审查：逐票通道原先自己写死号段，缺 689 导致沪市 CDR
        # （689009）永远查不到日线。两边号段必须逐字一致，否则同一只票会在
        # 缓存层与预热层被拼成不同市场前缀。实测 sh.689009 有数据、sz.689009 空表。
        from core.data_engine import DataEngine
        from scripts.prewarm_v5_kline import (BAOSTOCK_SH_PREFIXES,
                                              baostock_symbol)
        engine = DataEngine(initialize_legacy=False)
        self.assertEqual(BAOSTOCK_SH_PREFIXES, engine.SH_PREFIXES)
        self.assertEqual(baostock_symbol('689009'), 'sh.689009')
        self.assertEqual(baostock_symbol('302132'), 'sz.302132')
        for code in ('600000', '688981', '000001', '300750'):
            self.assertEqual(baostock_symbol(code)[3:], code)
