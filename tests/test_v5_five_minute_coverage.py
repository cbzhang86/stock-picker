import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

from core.five_minute_coverage_v5 import audit_five_minute_coverage
from core.pit_minute_store_v5 import append_minutes


class FiveMinuteCoverageTests(unittest.TestCase):
    def test_exact_tail_grid_and_t1_coverage_keep_missing_days_and_receipt_lag(self):
        friday = datetime(2026, 10, 30, 14, 20)
        monday = friday + timedelta(days=3)
        tuesday = monday + timedelta(days=1)
        downloaded = tuesday.replace(hour=20)
        labels = ([friday + timedelta(minutes=5 * i) for i in range(7)] +
                  [monday.replace(hour=9, minute=35), monday.replace(minute=50)])
        frame = pd.DataFrame({'market_time': labels, 'open': 10, 'high': 10, 'low': 10, 'close': 10,
                              'volume': 100, 'amount': 1000})
        days = [at.date() for at in (friday, monday, tuesday)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'five_minute.db'
            append_minutes(path, '600000', frame, source='baostock_5m', retrieved_at=downloaded,
                           frequency='5m_requested', adjustment_recorded='provider_declared_raw')
            report = audit_five_minute_coverage(path, '600000', days, audit_at=downloaded)
            self.assertEqual(report['session_count'], 3)
            self.assertEqual(report['dates_with_1450_label'], 2)
            self.assertEqual(report['dates_with_complete_tail_grid'], 1)
            self.assertEqual(report['dates_downloaded_by_decision'], 0)
            self.assertEqual(report['paired_complete_labels'], 1)
            self.assertEqual(report['sessions'][0]['next_session'], monday.date().isoformat())
            self.assertEqual(report['sessions'][2]['day_bar_count'], 0)
            self.assertIsNone(report['sessions'][2]['next_session_0935_label_present'])
            before = audit_five_minute_coverage(path, '600000', days, audit_at=tuesday)
            self.assertEqual(before['dates_with_any_bars'], 0)
