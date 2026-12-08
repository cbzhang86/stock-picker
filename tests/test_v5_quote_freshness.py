import unittest
from datetime import datetime
from unittest.mock import Mock, patch

import pandas as pd

from core.data_quality_monitor import DataQualityMonitor


class QuoteFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 10, 14, 50)
        self.quotes = pd.DataFrame({'code': ['000001', '000002', '000003'],
                                    'quote_time': ['20261110144930', '20261110144900',
                                                   '20261109150000']})
        self.quotes.attrs['expected_codes'] = 3

    def test_filters_stale_and_fails_low_market_coverage(self):
        fresh, reason = DataQualityMonitor.fresh_quotes(self.quotes, self.now)
        self.assertEqual(fresh['code'].tolist(), ['000001', '000002'])
        self.assertIsNotNone(reason)

    def test_all_fresh_pass_then_expire_during_processing(self):
        self.quotes.loc[2, 'quote_time'] = '20261110144959'
        fresh, reason = DataQualityMonitor.fresh_quotes(self.quotes, self.now)
        self.assertIsNone(reason)
        _, later_reason = DataQualityMonitor.fresh_quotes(fresh, datetime(2026, 11, 10, 14, 53))
        self.assertIsNotNone(later_reason)

    def test_source_timestamp_after_reception_is_not_known_data(self):
        self.quotes['quote_time'] = '20261110144930'
        self.quotes['quote_received_at'] = '2026-11-10T14:49:40'
        self.assertIsNone(DataQualityMonitor.fresh_quotes(self.quotes, self.now)[1])
        self.quotes.loc[0, 'quote_received_at'] = '2026-11-10T14:49:00'
        self.assertIsNotNone(DataQualityMonitor.fresh_quotes(self.quotes, self.now)[1])

    def test_missing_provenance_and_future_timestamps_fail(self):
        self.assertIsNotNone(DataQualityMonitor.fresh_quotes(self.quotes.drop(columns='quote_time'), self.now)[1])
        self.quotes['quote_time'] = '20261110145001'
        self.assertIsNotNone(DataQualityMonitor.fresh_quotes(self.quotes, self.now)[1])

    def test_duplicate_codes_fail(self):
        self.quotes.loc[1, 'code'] = '000001'
        self.assertIsNotNone(DataQualityMonitor.fresh_quotes(self.quotes, self.now)[1])

    def test_expired_universe_never_counts_as_market_coverage(self):
        self.quotes['quote_time'] = '20261110144930'
        self.quotes.attrs['universe_stale'] = True
        self.assertIn('股票池缓存已过期', DataQualityMonitor.fresh_quotes(self.quotes, self.now)[1])
        self.quotes.attrs['universe_stale'] = False
        self.quotes.attrs['universe_observed_at'] = '2026-11-10T14:19:00'
        self.assertIn('股票池快照已过期', DataQualityMonitor.fresh_quotes(self.quotes, self.now)[1])

    def test_formal_universe_requires_source_and_snapshot(self):
        self.assertIsNotNone(DataQualityMonitor.universe_provenance_reason(self.quotes))
        self.quotes.attrs.update(universe_snapshot_id='u1', universe_observed_at='2026-11-10T14:20:00',
                                 universe_source='test', universe_codes=('000001', '000002', '000003'))
        self.assertIsNone(DataQualityMonitor.universe_provenance_reason(self.quotes))

    def test_coverage_cannot_exceed_expected_universe(self):
        self.quotes.attrs['expected_codes'] = 2
        self.assertIsNotNone(DataQualityMonitor.fresh_quotes(self.quotes, self.now)[1])

    def test_selected_recommendation_requires_visible_positive_ask(self):
        quotes = pd.DataFrame({'code': ['000001'], 'ask1_price': [10.01], 'ask1_qty_raw': [10]})
        self.assertIsNone(DataQualityMonitor.selected_ask_reason(quotes, ['000001']))
        quotes.loc[0, 'ask1_qty_raw'] = 0
        self.assertIsNotNone(DataQualityMonitor.selected_ask_reason(quotes, ['000001']))
        self.assertIsNotNone(DataQualityMonitor.selected_ask_reason(quotes.drop(columns='ask1_price'), ['000001']))

    def test_selected_recommendation_requires_quote_trade_basics(self):
        quotes = pd.DataFrame({'code': ['000001'], 'name': ['平安银行'], 'price': [10], 'pre_close': [9.9],
                               'pct_chg': [1.01], 'volume': [100], 'amount': [10000], 'volume_ratio': [1.2],
                               'quote_received_at': ['2026-11-10T14:49:40']})
        self.assertIsNone(DataQualityMonitor.selected_quote_trade_reason(quotes, ['000001']))
        for column, value in [('pre_close', 0), ('pct_chg', None), ('volume', 0), ('amount', None), ('volume_ratio', None)]:
            broken = quotes.copy()
            broken.loc[0, column] = value
            self.assertIsNotNone(DataQualityMonitor.selected_quote_trade_reason(broken, ['000001']))
        quotes.loc[0, 'name'] = '*ST 示例'
        self.assertIsNotNone(DataQualityMonitor.selected_quote_trade_reason(quotes, ['000001']))

    def test_volume_ratio_coverage_is_checked_before_scoring(self):
        candidates = [{'code': str(i), 'volume_ratio': 1.1} for i in range(4)]
        candidates.append({'code': '4', 'volume_ratio': None})
        valid, reason = DataQualityMonitor.candidates_with_volume_ratio(candidates)
        self.assertIsNone(reason)
        self.assertEqual(len(valid), 4)
        candidates[0]['volume_ratio'] = float('nan')
        valid, reason = DataQualityMonitor.candidates_with_volume_ratio(candidates)
        self.assertIsNotNone(reason)
        self.assertEqual(len(valid), 3)

    def test_continuous_auction_window_excludes_closing_auction(self):
        self.assertIsNone(DataQualityMonitor.decision_window_reason(self.now))
        self.assertIsNone(DataQualityMonitor.decision_window_reason(datetime(2026, 11, 10, 9, 30)))
        self.assertIsNone(DataQualityMonitor.decision_window_reason(datetime(2026, 11, 10, 13, 0)))
        self.assertIsNotNone(DataQualityMonitor.decision_window_reason(datetime(2026, 11, 10, 11, 30)))
        self.assertIsNotNone(DataQualityMonitor.decision_window_reason(datetime(2026, 11, 10, 14, 57)))
        self.assertIsNotNone(DataQualityMonitor.decision_window_reason(datetime(2026, 11, 10, 15, 11)))

    def test_recommendation_must_still_be_fresh_when_consumed(self):
        rec = [{'code': '000001', 'quote_cutoff': '20261110144900'}]
        self.assertIsNone(DataQualityMonitor.recommendation_freshness_reason(rec, self.now))
        self.assertIsNotNone(DataQualityMonitor.recommendation_freshness_reason(rec, datetime(2026, 11, 10, 14, 52)))
        self.assertIsNotNone(DataQualityMonitor.recommendation_freshness_reason([{'code': '000001'}], self.now))
        rec[0]['universe_observed_at'] = '2026-11-10T14:19:00'
        self.assertIsNotNone(DataQualityMonitor.recommendation_freshness_reason(rec, self.now))

    def test_selected_stock_requires_recent_complete_daily_bars(self):
        from datetime import date
        bars = pd.DataFrame({'date': pd.date_range('2026-10-13', periods=20, freq='B'),
                             'preclose': [10.0] * 20})
        bars.attrs['v5_provenance'] = {'source': 'test', 'snapshot_id': 'test-id',
            'adjustment': 'none', 'return_reference': 'provider_preclose',
            'retrieved_at': '2026-11-10T14:49:00'}
        rec = [{'code': '600000', '_src': {'kline_df': bars}}]
        sessions = list(bars['date'].dt.date)
        with patch('core.trading_calendar.cached_trading_days_readonly', return_value=sessions):
            self.assertIsNone(DataQualityMonitor.recommendation_kline_reason(rec, bars['date'].max().date(), self.now))
            self.assertIsNotNone(DataQualityMonitor.recommendation_kline_reason(rec, date(2026, 11, 10), self.now))
            self.assertIsNotNone(DataQualityMonitor.recommendation_kline_reason([{'code': '600000'}], date(2026, 11, 10), self.now))
            missing = pd.concat([pd.DataFrame({'date': [pd.Timestamp('2026-10-12')]}),
                                 bars.drop(index=2)], ignore_index=True)
            missing.attrs = bars.attrs.copy()
            self.assertIsNotNone(DataQualityMonitor.recommendation_kline_reason(
                [{'code': '600000', '_src': {'kline_df': missing}}], bars['date'].max().date(), self.now))
            unverified = bars.copy()
            unverified.attrs = {**bars.attrs, 'v5_provenance': {
                **bars.attrs['v5_provenance'],
                'return_reference': 'unverified_previous_row_close'}}
            self.assertIsNotNone(DataQualityMonitor.recommendation_kline_reason(
                [{'code': '600000', '_src': {'kline_df': unverified}}],
                bars['date'].max().date(), self.now))

    def test_amount_factor_cannot_use_missing_or_unlabelled_amount(self):
        bars = pd.DataFrame({'amount': [1000.0] * 30})
        self.assertIsNotNone(DataQualityMonitor.amount_factor_coverage_reason([{'kline_df': bars}]))
        bars.attrs['v5_provenance'] = {'amount_unit': 'CNY'}
        self.assertIsNone(DataQualityMonitor.amount_factor_coverage_reason([{'kline_df': bars}]))
        bars.loc[0, 'amount'] = float('inf')
        self.assertIsNotNone(DataQualityMonitor.amount_factor_coverage_reason([{'kline_df': bars}]))
        bars = pd.DataFrame({'amount': [1000.0] * 31})
        bars.attrs['v5_provenance'] = {'amount_unit': 'CNY'}
        bars.loc[30, 'amount'] = float('nan')
        self.assertIsNotNone(DataQualityMonitor.amount_factor_coverage_reason([{'kline_df': bars}]))
        bars.loc[30, 'amount'] = 1000
        bars.loc[0, 'amount'] = float('nan')
        self.assertIsNotNone(DataQualityMonitor.amount_factor_coverage_reason([{'kline_df': bars}]))
        good = pd.DataFrame({'amount': [1000.0] * 30})
        good.attrs['v5_provenance'] = {'amount_unit': 'CNY'}
        candidates = [{'code': 'good', 'kline_df': good}, {'code': 'bad', 'kline_df': bars}]
        self.assertEqual([x['code'] for x in DataQualityMonitor.amount_factor_valid_candidates(candidates)], ['good'])

    def test_strategy_stops_before_market_assessment_when_quotes_are_stale(self):
        from strategies.short_term import ShortTermStrategy
        strategy = ShortTermStrategy.__new__(ShortTermStrategy)
        strategy.data_engine = Mock()
        strategy.data_engine.get_all_quotes.return_value = self.quotes
        strategy.data_engine.get_data_source_summary.return_value = {}
        strategy._emit_run_context = Mock()
        strategy._assess_market = Mock()
        with patch('core.trading_calendar.beijing_now', return_value=self.now):
            result = strategy.run()
        self.assertIn('数据时效熔断', result[0]['skip_reason'])
        strategy._assess_market.assert_not_called()

    def test_operator_authorized_g_factor_continues_with_visible_notice(self):
        from strategies.short_term import ShortTermStrategy
        strategy = ShortTermStrategy.__new__(ShortTermStrategy)
        self.quotes['quote_time'] = '20261110144930'
        strategy.data_engine = Mock()
        strategy.data_engine.get_all_quotes.return_value = self.quotes
        strategy.data_engine.get_data_source_summary.return_value = {}
        strategy.scoring_model = Mock()
        strategy.scoring_model.get_weights.return_value = {'liq_dev': 0.14}
        strategy._emit_run_context = Mock()
        strategy._assess_market = Mock(return_value={
            'total': 0, 'level': '极差市', 'skip': True, 'details': {}})
        strategy.shadow_enabled = False
        with patch('core.trading_calendar.beijing_now', return_value=self.now):
            result = strategy.run()
        self.assertIn('市场赚钱效应较差', result[0]['skip_reason'])
        strategy._assess_market.assert_called_once()
        self.assertIsNone(DataQualityMonitor.liq_dev_decision_time_reason())
        self.assertIn('人工授权分阶段启用', strategy._model_notices[0])

    def test_unvalidated_alternative_weights_cannot_bypass_model_gate(self):
        from strategies.short_term import ShortTermStrategy
        strategy = ShortTermStrategy.__new__(ShortTermStrategy)
        self.quotes['quote_time'] = '20261110144930'
        strategy.data_engine = Mock()
        strategy.data_engine.get_all_quotes.return_value = self.quotes
        strategy.data_engine.get_data_source_summary.return_value = {}
        strategy.scoring_model = Mock()
        strategy._emit_run_context = Mock()
        strategy._assess_market = Mock()
        for weight in (0, -0.14):
            strategy.scoring_model.get_weights.return_value = {'liq_dev': weight}
            with patch('core.trading_calendar.beijing_now', return_value=self.now):
                result = strategy.run()
            self.assertIn('模型口径熔断', result[0]['skip_reason'])
        strategy.scoring_model.rank_stocks.assert_not_called()
        strategy._assess_market.assert_not_called()

    def test_g_factor_notice_is_rendered_in_briefing_and_report(self):
        from reports.backtest_report import generate_daily_report
        from scripts.eod_stock_picker import _short_briefing
        notice = DataQualityMonitor.liq_dev_decision_time_notice()
        rec = {'code': '000001', 'name': '测试', 'price': 10, 'score': 70,
               'quote_cutoff': '20261204145000', 'model_notices': [notice]}
        self.assertIn(notice, _short_briefing([rec]))
        self.assertIn(notice, generate_daily_report([rec], 'short'))


if __name__ == '__main__':
    unittest.main()
