import unittest
from unittest.mock import Mock, patch
from datetime import date

import pandas as pd

from core.baostock_rows import read_complete_rows
from core.data_engine import DataEngine
from scripts.calibrate_slippage import fetch_min1


class DataSourceContractTests(unittest.TestCase):
    def test_quote_retry_does_not_keep_rows_from_failed_attempt(self):
        engine = DataEngine.__new__(DataEngine)
        engine.cache = {}
        engine.SH_PREFIXES = ('600',)
        engine._recover_sources = Mock()
        engine._get_all_codes = Mock(return_value=['600000'])
        engine._update_source_status = Mock()
        fields = ['1'] * 50
        fields[1] = 'fixture'
        fields[30] = '20261117144900'
        valid = 'v_sh600000="' + '~'.join(fields) + '";'
        first = Mock(text=valid + '\nbroken~without-quote')
        second = Mock(text=valid)
        with patch('core.data_engine._QUOTES_CACHE', {}), \
             patch('core.data_engine._session.get', side_effect=[first, second]) as fetch, \
             patch('core.data_engine.time.sleep'):
            result = engine.get_all_quotes()
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(result['code'].tolist(), ['600000'])
        self.assertFalse(result['code'].duplicated().any())

    def test_minute_requests_use_frequency_and_paginate(self):
        dates = pd.date_range('2026-11-02 09:30', periods=1600, freq='min')
        pages = [pd.DataFrame({'datetime': dates[:800], 'close': 10, 'volume': 1}),
                 pd.DataFrame({'datetime': dates[800:], 'close': 10, 'volume': 1}),
                 pd.DataFrame()]
        client = Mock()
        client.bars.side_effect = pages
        engine = Mock()
        engine._get_mootdx_client.return_value = client
        fetch_min1(engine, '1', 5)
        self.assertEqual([c.kwargs['start'] for c in client.bars.call_args_list], [0, 800, 1600])
        self.assertTrue(all(c.kwargs['frequency'] == 8 and c.kwargs['offset'] == 800
                            for c in client.bars.call_args_list))

    def test_adjusted_baostock_data_cannot_enter_raw_cache(self):
        engine = DataEngine.__new__(DataEngine)
        with self.assertRaises(ValueError):
            engine._fetch_kline_baostock('600000', '2026-01-01', '2026-02-01',
                                          adjustflag='1', use_cache=True)

    def test_baostock_daily_pagination_failure_cannot_write_cache(self):
        from baostock.common.contants import BAOSTOCK_PER_PAGE_COUNT, MESSAGE_SPLIT
        from baostock.data.resultset import ResultData

        result = ResultData()
        result.error_code = '0'
        result.msg_type = '00'
        result.cur_page_num = '1'
        result.msg_body = MESSAGE_SPLIT.join(('query', 'user', '1'))
        result.data = [['2026-11-09', '10', '11', '9', '10', '10', '100']] * BAOSTOCK_PER_PAGE_COUNT
        engine = DataEngine.__new__(DataEngine)
        engine.SH_PREFIXES = ('600',)
        engine._save_kline_to_cache = Mock()
        engine._update_source_status = Mock()
        with patch('baostock.login', return_value=Mock(error_code='0')), patch('baostock.logout') as logout, \
             patch('baostock.query_history_k_data_plus', return_value=result), \
             patch('baostock.data.resultset.sock.send_msg', return_value=None) as next_page:
            frame = engine._fetch_kline_baostock('600000', '2026-11-01', '2026-11-10', adjustflag='3', use_cache=True)
        next_page.assert_called_once()
        logout.assert_called_once()
        self.assertEqual(result.error_code, '0')
        self.assertTrue(frame.empty)
        engine._save_kline_to_cache.assert_not_called()
        engine._update_source_status.assert_called_once_with(
            'baostock_kline', False, 'BaoStock 分页未确认完成，拒绝返回部分数据')

    def test_baostock_short_terminal_page_is_consumed(self):
        from baostock.data.resultset import ResultData

        result = ResultData()
        result.error_code = '0'
        result.data = [['one']]
        self.assertEqual(read_complete_rows(result), [['one']])

    def test_baostock_explicit_full_market_single_page_is_consumed(self):
        from baostock.data.resultset import ResultData
        result = ResultData()
        result.error_code = '0'
        result.data = [['one']] * 501
        result.per_page_count = '20000'
        self.assertEqual(len(read_complete_rows(result)), 501)

    def test_daily_bars_use_explicit_frequency(self):
        engine = DataEngine.__new__(DataEngine)
        client = Mock()
        client.bars.return_value = None
        engine._get_mootdx_client = Mock(return_value=client)
        engine._fetch_kline_mootdx('600000', '2026-01-01', '2026-02-01')
        self.assertEqual(client.bars.call_args.kwargs['frequency'], 9)

    def test_eastmoney_raw_mapping_requests_unadjusted_prices(self):
        engine = DataEngine.__new__(DataEngine)
        engine.SH_PREFIXES, engine.SZ_PREFIXES = ('600',), ('000',)
        session = Mock()
        session.get.return_value.json.return_value = {'data': {'klines': ['2026-11-10,10.06,10.20,10.24,10.00,477827,485074221']}}
        manager = Mock()
        manager.__enter__ = Mock(return_value=session)
        manager.__exit__ = Mock(return_value=False)
        with patch('core.data_engine.requests.Session', return_value=manager):
            frame = engine._fetch_kline_eastmoney_raw('600000', '2026-11-01', '2026-11-10')
        self.assertEqual(session.get.call_args.kwargs['params']['fqt'], '0')
        self.assertEqual(frame.iloc[0]['volume'], 477827)
        self.assertEqual(frame.iloc[0]['amount'], 485074221)

    def test_stale_cache_and_stale_fallback_are_not_returned_or_saved(self):
        engine = DataEngine.__new__(DataEngine)
        stale = pd.DataFrame({'date': pd.to_datetime(['2026-11-06']), 'close': [10]})
        engine._required_kline_date = Mock(return_value=date(2026, 11, 9))
        engine._get_kline_from_cache = Mock(return_value=stale)
        engine._fetch_kline_mootdx = Mock(return_value=stale)
        engine._fetch_kline_sina = Mock(return_value=stale)
        engine._fetch_kline_baostock = Mock(return_value=stale)
        engine._save_kline_to_cache = Mock()
        result = engine.get_kline('600000', '2026-11-01', '2026-11-10')
        self.assertTrue(result.empty)
        engine._save_kline_to_cache.assert_not_called()
        self.assertEqual(engine._fetch_kline_baostock.call_args.kwargs['adjustflag'], '3')

    def test_intraday_requires_previous_completed_trading_day(self):
        from datetime import datetime
        with patch('core.trading_calendar.beijing_now', return_value=datetime(2026, 11, 10, 14, 50)), \
             patch('core.trading_calendar.is_trading_day_readonly', return_value=True), \
             patch('core.trading_calendar.last_trading_day_readonly', return_value=date(2026, 11, 9)) as last:
            self.assertEqual(DataEngine._required_kline_date('2026-11-10'), date(2026, 11, 9))
            last.assert_called_once_with(date(2026, 11, 9))

    def test_historical_end_date_is_inclusive(self):
        from datetime import datetime
        with patch('core.trading_calendar.beijing_now', return_value=datetime(2026, 11, 10, 16)), \
             patch('core.trading_calendar.is_trading_day_readonly', return_value=False), \
             patch('core.trading_calendar.last_trading_day_readonly', return_value=date(2026, 11, 6)) as last:
            self.assertEqual(DataEngine._required_kline_date('2026-11-08'), date(2026, 11, 6))
            last.assert_called_once_with(date(2026, 11, 8))

    def test_formal_path_bypasses_unattributed_cache_and_preserves_source(self):
        engine = DataEngine.__new__(DataEngine)
        dates = pd.bdate_range(end='2026-11-09', periods=20)
        raw = pd.DataFrame({'date': dates, 'open': 10, 'high': 11, 'low': 9,
                            'close': 10, 'volume': 100})
        engine._required_kline_date = Mock(return_value=date(2026, 11, 9))
        engine._get_kline_from_cache = Mock(return_value=raw)
        engine._v5_kline_cache_path = 'not-used-in-test.db'
        engine._fetch_kline_eastmoney_raw = Mock(return_value=None)
        engine._fetch_kline_mootdx = Mock(return_value=raw)
        engine._save_kline_to_cache = Mock()
        engine._update_source_status = Mock()
        engine._calc_kline_indicators = lambda frame: frame
        with patch('core.trading_calendar.beijing_now', return_value=pd.Timestamp('2026-11-10 14:49')), \
             patch('core.v5_kline_cache.read_snapshot', return_value=None), \
             patch('core.v5_kline_cache.append_snapshot', return_value='test-snapshot'):
            out = engine.get_kline('600000', '2026-10-01', '2026-11-10', require_provenance=True)
        engine._get_kline_from_cache.assert_not_called()
        engine._save_kline_to_cache.assert_not_called()
        self.assertEqual(out.attrs['v5_provenance']['source'], 'mootdx')
        self.assertEqual(out.attrs['v5_provenance']['adjustment'], 'none')

    def test_verified_cache_reuses_prior_snapshot_without_network(self):
        import tempfile
        from pathlib import Path
        from datetime import datetime
        from core.v5_kline_cache import append_snapshot
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / 'v5.db')
            raw = pd.DataFrame({'date': pd.bdate_range(end='2026-11-09', periods=20),
                                'open': 10, 'high': 11, 'low': 9, 'close': 10, 'volume': 100})
            append_snapshot(path, '600000', raw, source='eastmoney', retrieved_at=datetime(2026, 11, 10, 9),
                            required_date=date(2026, 11, 9))
            engine = DataEngine.__new__(DataEngine)
            engine._v5_kline_cache_path = path
            engine._required_kline_date = Mock(return_value=date(2026, 11, 9))
            engine._fetch_kline_mootdx = Mock()
            engine._calc_kline_indicators = lambda frame: frame
            with patch('core.trading_calendar.beijing_now', return_value=datetime(2026, 11, 10, 14, 49)):
                out = engine.get_kline('600000', '2026-10-01', '2026-11-10', require_provenance=True)
            engine._fetch_kline_mootdx.assert_not_called()
            self.assertEqual(out.attrs['v5_provenance']['source'], 'eastmoney')

    def test_cache_only_reuses_baostock_and_never_calls_provider(self):
        import tempfile
        from pathlib import Path
        from datetime import datetime
        from core.v5_kline_cache import append_snapshot
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / 'v5.db')
            raw = pd.DataFrame({'date': pd.bdate_range(end='2026-11-09', periods=30),
                                'open': 10, 'high': 11, 'low': 9, 'close': 10,
                                'volume': 100, 'amount': 1000})
            append_snapshot(path, '600000', raw, source='baostock',
                            retrieved_at=datetime(2026, 11, 10, 9),
                            required_date=date(2026, 11, 9))
            engine = DataEngine.__new__(DataEngine)
            engine._v5_kline_cache_path = path
            engine._required_kline_date = Mock(return_value=date(2026, 11, 9))
            engine._fetch_kline_eastmoney_raw = Mock()
            engine._fetch_kline_mootdx = Mock()
            engine._fetch_kline_sina = Mock()
            engine._fetch_kline_baostock = Mock()
            engine._calc_kline_indicators = lambda frame: frame
            with patch('core.trading_calendar.beijing_now',
                       return_value=datetime(2026, 11, 10, 14, 50)):
                out = engine.get_kline('600000', '2026-09-01', '2026-11-10',
                                       require_provenance=True, cache_only=True)
            self.assertEqual(out.attrs['v5_provenance']['source'], 'baostock')
            engine._fetch_kline_eastmoney_raw.assert_not_called()
            engine._fetch_kline_mootdx.assert_not_called()
            engine._fetch_kline_sina.assert_not_called()
            engine._fetch_kline_baostock.assert_not_called()

    def test_source_cannot_return_or_cache_incomplete_bar(self):
        engine = DataEngine.__new__(DataEngine)
        engine._required_kline_date = Mock(return_value=date(2026, 11, 9))
        engine._get_kline_from_cache = Mock(return_value=None)
        engine._fetch_kline_mootdx = Mock(return_value=None)
        engine._fetch_kline_sina = Mock(return_value=pd.DataFrame({
            'date': pd.to_datetime(['2026-11-09', '2026-11-10']), 'close': [10, 11]}))
        engine._save_kline_to_cache = Mock()
        engine._calc_kline_indicators = lambda df: df
        result = engine.get_kline('600000', '2026-11-01', '2026-11-10')
        self.assertEqual(result['date'].dt.date.tolist(), [date(2026, 11, 9)])
        self.assertEqual(len(engine._save_kline_to_cache.call_args.args[1]), 1)


if __name__ == '__main__':
    unittest.main()
