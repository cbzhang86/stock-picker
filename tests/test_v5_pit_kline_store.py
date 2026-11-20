import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from core.pit_kline_store import append_price, prices_as_of


class PitKlineTests(unittest.TestCase):
    def test_late_arriving_historical_price_never_appears_earlier(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'prices.db'
            m = datetime(2026, 11, 9, 15)
            received = m + timedelta(days=1)
            append_price(path, code='600000', market_time=m, available_at=received, source='test', close='10')
            self.assertEqual(prices_as_of(path, '600000', m + timedelta(hours=1), source='test'), [])
            self.assertEqual(len(prices_as_of(path, '600000', received, source='test')), 1)
            append_price(path, code='600000', market_time=m, available_at=received + timedelta(minutes=1), source='test', close='11')
            append_price(path, code='600000', market_time=m, available_at=received, source='other', close='20')
            self.assertEqual(str(prices_as_of(path, '600000', received, source='test')[0]['close']), '10')
            self.assertEqual(str(prices_as_of(path, '600000', received + timedelta(minutes=2), source='test')[0]['close']), '11')
            with self.assertRaises(ValueError):
                append_price(path, code='600000', market_time=m, available_at=m - timedelta(seconds=1), source='test', close=10)
