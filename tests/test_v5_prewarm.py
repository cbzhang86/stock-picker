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

    def test_ready_requires_actual_complete_turnover(self):
        bars = pd.DataFrame({'amount': [1000.0] * 30})
        self.assertTrue(factor_history_ready(bars, 'eastmoney'))
        self.assertTrue(factor_history_ready(bars, 'baostock'))
        self.assertFalse(factor_history_ready(bars, 'sina'))
        bars.loc[29, 'amount'] = None
        self.assertFalse(factor_history_ready(bars, 'eastmoney'))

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
        row[9] = '2'
        with self.assertRaisesRegex(ValueError, '复权'):
            _parse_bulk_rows([row], date(2026, 11, 9), {'600000'})

    def test_parses_unadjusted_per_code_rows(self):
        row = ['2026-11-09', 'sh.600000', '10', '11', '9', '10', '1000',
               '10000', '3', '1']
        parsed = _parse_code_rows([row], {'2026-11-09'}, '600000')
        self.assertEqual(parsed[0]['amount'], 10000.0)
        row[8] = '2'
        with self.assertRaisesRegex(ValueError, '复权'):
            _parse_code_rows([row], {'2026-11-09'}, '600000')

    def test_bootstrap_then_incremental_cache_without_provider_calls_in_tail(self):
        codes = ['000001', '600000']
        bootstrap_days = list(pd.bdate_range(end='2026-11-09', periods=30))
        session_strings = [item.date().isoformat() for item in bootstrap_days]

        def fake_fetch(days, wanted):
            return ({code: [{'date': day.isoformat(), 'open': 10, 'high': 11,
                             'low': 9, 'close': 10, 'volume': 1000,
                             'amount': 10000} for day in days]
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
            self.assertEqual(first['sessions_fetched'], 30)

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
