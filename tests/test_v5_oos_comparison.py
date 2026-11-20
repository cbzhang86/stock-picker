import unittest
import pandas as pd
from core.oos_comparison import paired_block_bootstrap


class PairedBootstrapTests(unittest.TestCase):
    def test_identical_series_have_zero_delta(self):
        values = [0.001, -0.002] * 20
        result = paired_block_bootstrap(values, values, pd.bdate_range('2026-01-01', periods=40), samples=100)
        self.assertEqual((result['mean_daily_difference'], result['ci_low'], result['ci_high']), (0, 0, 0))

    def test_invalid_alignment_is_rejected(self):
        with self.assertRaises(ValueError):
            paired_block_bootstrap([0] * 20, [0] * 19, pd.bdate_range('2026-01-01', periods=20))

    def test_two_timestamps_on_one_day_are_not_two_daily_returns(self):
        dates = list(pd.bdate_range('2026-01-01', periods=19))
        dates.insert(1, dates[0] + pd.Timedelta(hours=1))
        with self.assertRaises(ValueError):
            paired_block_bootstrap([0] * 20, [0] * 20, dates)
