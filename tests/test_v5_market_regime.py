import unittest
from datetime import datetime
import pandas as pd
from core.market_regime_v5 import market_regime


class MarketRegimeTests(unittest.TestCase):
    def test_fresh_cross_section_and_predeclared_thresholds(self):
        quotes = pd.DataFrame({'code': ['000001', '000002', '600000'],
                               'quote_time': ['20261110144930'] * 3,
                               'pct_chg': [-1, -2, 1]})
        quotes.attrs['expected_codes'] = 3
        args = dict(snapshot_received_at=datetime(2026, 11, 10, 14, 49, 45), quote_source='fixture',
                    weak_breadth=.4, strong_breadth=.7, weak_median_pct=-.5, strong_median_pct=.5)
        result = market_regime(quotes, datetime(2026, 11, 10, 14, 50), **args)
        self.assertEqual(result['regime'], 'weak')
        self.assertEqual(result['n'], 3)
        quotes.loc[0, 'quote_time'] = '20261110145100'
        with self.assertRaises(ValueError):
            market_regime(quotes, datetime(2026, 11, 10, 14, 50), **args)
        quotes.loc[0, 'quote_time'] = '20261110144950'
        with self.assertRaises(ValueError):
            market_regime(quotes, datetime(2026, 11, 10, 14, 50), **args)

    def test_combined_fresh_and_price_coverage_uses_full_universe(self):
        quotes = pd.DataFrame({'code': [str(i).zfill(6) for i in range(10)],
                               'quote_time': ['20261110144930'] * 8 + ['20261110144000'] * 2,
                               'pct_chg': [1] * 7 + [None] * 3})
        quotes.attrs['expected_codes'] = 10
        with self.assertRaises(ValueError):
            market_regime(quotes, datetime(2026, 11, 10, 14, 50),
                          snapshot_received_at=datetime(2026, 11, 10, 14, 49, 45),
                          quote_source='fixture', weak_breadth=.4, strong_breadth=.7,
                          weak_median_pct=-.5, strong_median_pct=.5)
