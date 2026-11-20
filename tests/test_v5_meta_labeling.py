import unittest
import pandas as pd
from core.meta_labeling_v5 import fit_meta_label


class MetaLabelTests(unittest.TestCase):
    def test_forward_primary_and_secondary_training(self):
        frame = pd.DataFrame({'signal_time': pd.to_datetime(['2026-01-02', '2026-01-03', '2026-01-06']),
                              'label_end': pd.to_datetime(['2026-01-03', '2026-01-04', '2026-01-07']),
                              'label_available_at': pd.to_datetime(['2026-01-03', '2026-01-04', '2026-01-07']),
                              'feature_available_at': pd.to_datetime(['2026-01-02', '2026-01-03', '2026-01-06']),
                              'primary_labels_available_through': pd.to_datetime(['2026-01-01', '2026-01-01', '2026-01-04']),
                              'primary_side': [1, 1, 1], 'net_return': [-0.01, 0.01, 0.02],
                              'factor': [1, 2, 3]})
        result = fit_meta_label(frame, ['factor'], '2026-01-05', '2026-01-06', '2026-01-08')
        self.assertEqual(result.index.tolist(), [2])
        self.assertTrue(0 <= result.iloc[0] <= 1)
        frame.loc[2, ['label_end', 'label_available_at']] = pd.NaT
        frame.loc[2, 'net_return'] = float('nan')
        result = fit_meta_label(frame, ['factor'], '2026-01-05', '2026-01-06', '2026-01-08')
        self.assertEqual(result.index.tolist(), [2])
        frame.loc[2, 'primary_labels_available_through'] = frame.loc[2, 'signal_time']
        with self.assertRaises(ValueError):
            fit_meta_label(frame, ['factor'], '2026-01-05', '2026-01-06', '2026-01-08')
        with self.assertRaises(ValueError):
            fit_meta_label(frame, ['net_return'], '2026-01-05', '2026-01-06', '2026-01-08')
