import unittest
from datetime import datetime
from scripts.prewarm_v5_kline import prewarm
from scripts.prewarm_v5_kline import factor_history_ready
import pandas as pd


class PrewarmTests(unittest.TestCase):
    def test_ready_requires_actual_complete_turnover(self):
        bars = pd.DataFrame({'amount': [1000.0] * 30})
        self.assertTrue(factor_history_ready(bars, 'eastmoney'))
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
