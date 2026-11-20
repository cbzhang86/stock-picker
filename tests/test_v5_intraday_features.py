import unittest
import pandas as pd
from core.intraday_features import tail_price_features, tail_quote_features, same_time_amount_deviation


class IntradayFeatureTests(unittest.TestCase):
    def test_future_and_late_arriving_bars_do_not_enter_signal(self):
        bars = pd.DataFrame({'bar_end': ['2026-11-10 14:20', '2026-11-10 14:48', '2026-11-10 14:49', '2026-11-10 14:51'],
                             'available_at': ['2026-11-10 14:20', '2026-11-10 14:48', '2026-11-10 14:52', '2026-11-10 14:51'],
                             'close': [10, 11, 100, 200]})
        result = tail_price_features(bars, '2026-11-10 14:50')
        self.assertAlmostEqual(result['trend_return'], 0.1)
        self.assertAlmostEqual(result['reversal_return'], -0.1)

    def test_unverifiable_bar_rejected(self):
        bars = pd.DataFrame({'bar_end': ['2026-11-10 14:30'], 'available_at': ['2026-11-10 14:29'], 'close': [10]})
        with self.assertRaises(ValueError):
            tail_price_features(bars, '2026-11-10 14:50')

    def test_quote_snapshots_keep_first_arrival_and_exclude_future(self):
        quotes = pd.DataFrame({'source_time': ['20261110142000', '20261110144800', '20261110144800', '20261110144900'],
                               'received_at': ['2026-11-10 14:20:01', '2026-11-10 14:48:01', '2026-11-10 14:48:10', '2026-11-10 14:51:00'],
                               'price': [10, 11, 100, 200], 'code': ['600000'] * 4, 'source': ['test'] * 4})
        result = tail_quote_features(quotes, '2026-11-10 14:50')
        self.assertAlmostEqual(result['trend_return'], 0.1)
        self.assertEqual(result['observations'], 2)
        quotes.loc[1, 'code'] = '000001'
        with self.assertRaises(ValueError):
            tail_quote_features(quotes, '2026-11-10 14:50')

    def test_same_time_amount_requires_actual_history_and_excludes_late_data(self):
        history = pd.bdate_range(end='2026-11-09', periods=30)
        days = list(history) + [pd.Timestamp('2026-11-10')]
        rows = [{'code': '600000', 'source_time': day.strftime('%Y%m%d') + '144900',
                 'received_at': day.strftime('%Y-%m-%d') + ' 14:49:05',
                 'amount': 500 if day.day == 10 and day.month == 11 else 1000,
                 'source': 'tencent_quote', 'amount_unit': 'CNY_from_10000_CNY'} for day in days]
        rows.append({'code': '600000', 'source_time': '20261110144930', 'received_at': '2026-11-10 14:51:00',
                     'amount': 999999, 'source': 'tencent_quote', 'amount_unit': 'CNY_from_10000_CNY'})
        result = same_time_amount_deviation(pd.DataFrame(rows), '2026-11-10 14:50', history.date)
        self.assertEqual(result['history_days'], 30)
        self.assertLess(result['deviation'], 0)
        self.assertIsNone(same_time_amount_deviation(pd.DataFrame(rows[1:]), '2026-11-10 14:50', history.date))

    def test_same_time_amount_compares_historical_receipt_at_subsecond_cutoff(self):
        common = {'code': '600000', 'source': 'tencent_quote', 'amount_unit': 'CNY_from_10000_CNY'}
        historical = pd.Timestamp('2026-11-09')
        current = pd.Timestamp('2026-11-10')
        data = pd.DataFrame([
            {**common, 'source_time': '20261109144959', 'received_at': historical + pd.Timedelta('14:50:00.250'),
             'amount': 1000},
            {**common, 'source_time': '20261110144959', 'received_at': current + pd.Timedelta('14:49:59.900'),
             'amount': 1000},
        ])
        cutoff = current + pd.Timedelta('14:50:00.249999')
        args = (data, cutoff, [historical.date()])
        self.assertIsNone(same_time_amount_deviation(*args, min_history=1))
        result = same_time_amount_deviation(data, cutoff + pd.Timedelta(microseconds=1), [historical.date()], min_history=1)
        self.assertEqual(result['deviation'], 0)
