import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from core.pit_minute_store_v5 import append_minutes, minutes_as_of
from scripts.collect_v5_baostock_minutes import five_minute_frame


class BaoStockMinuteTests(unittest.TestCase):
    def test_observed_bar_keeps_its_download_cutoff_and_five_minute_identity(self):
        decision = datetime(2026, 11, 2, 14, 50)
        downloaded = decision.replace(hour=20)
        row = {'date': '2026-11-02', 'time': '20261102145000000', 'code': 'sh.688548',
               'open': '10', 'high': '10.1', 'low': '9.9', 'close': '10',
               'volume': '100', 'amount': '1000', 'adjustflag': '3'}
        for bad in ({**row, 'code': 'sz.000001'}, {**row, 'adjustflag': '2'},
                    {**row, 'time': '20261102145100000'}):
            with self.assertRaises(ValueError):
                five_minute_frame('688548', [bad], start=decision.date(), end=decision.date())
        frame = five_minute_frame('688548', [row], start=decision.date(), end=decision.date())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'minute.db'
            append_minutes(path, '688548', frame, source='baostock_5m', retrieved_at=downloaded,
                           frequency='5m_requested', adjustment_recorded='provider_declared_raw')
            self.assertTrue(minutes_as_of(path, '688548', as_of=decision, source='baostock_5m').empty)
            recorded = minutes_as_of(path, '688548', as_of=downloaded, source='baostock_5m').iloc[0]
            self.assertEqual(recorded['market_time'], decision.isoformat())
            self.assertEqual(recorded['frequency'], '5m_requested')
            self.assertEqual(recorded['adjustment_recorded'], 'provider_declared_raw')
