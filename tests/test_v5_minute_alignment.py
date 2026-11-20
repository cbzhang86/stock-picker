import unittest

import pandas as pd

from scripts.audit_v5_minute_alignment import compare_minute_labels


class MinuteAlignmentTests(unittest.TestCase):
    def test_compares_clock_offsets_without_filling_missing_minutes(self):
        times = pd.date_range('2026-11-20 14:44', periods=9, freq='min')
        sina = pd.DataFrame({'market_time': times, 'open': range(10, 19), 'close': range(10, 19),
                             'high': range(10, 19), 'low': range(10, 19), 'volume': [100] * 9})
        record = ['202611201450', '12', '16', '16', '12', '5']
        report = compare_minute_labels(sina, [record])
        entry = {row['offset_minutes']: row for row in report if row['group'] == 'entry_label'}
        self.assertEqual([entry[shift]['ohlc_matches'] for shift in (-1, 0, 1)], [0, 1, 0])
        self.assertEqual(entry[0]['raw_volume_ratio_median'], 100)
        sparse = compare_minute_labels(sina.drop(index=4), [record])
        same_label = next(row for row in sparse if row['group'] == 'entry_label' and row['offset_minutes'] == 0)
        self.assertEqual(same_label['pairs'], 0)
        self.assertIsNone(same_label['raw_volume_ratio_median'])
        with self.assertRaisesRegex(ValueError, '标签重复'):
            compare_minute_labels(sina, [record, record])
