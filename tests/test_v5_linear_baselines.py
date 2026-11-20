import unittest
import pandas as pd
from core.linear_baselines import fit_baselines


class LinearBaselineTests(unittest.TestCase):
    def test_predictions_only_for_forward_test(self):
        frame = pd.DataFrame({'signal_time': pd.to_datetime(['2026-01-01', '2026-01-02', '2026-01-05']),
                              'label_end': pd.to_datetime(['2026-01-02', '2026-01-03', '2026-01-06']),
                              'label_available_at': pd.to_datetime(['2026-01-02', '2026-01-03', '2026-01-06']),
                              'feature_available_at': pd.to_datetime(['2026-01-01', '2026-01-02', '2026-01-05']),
                              'factor': [1, 2, 3], 'net_return': [-0.01, 0.01, 0.02]})
        result = fit_baselines(frame, ['factor'], '2026-01-04', '2026-01-05', '2026-01-07')
        self.assertEqual(result.index.tolist(), [2])
        self.assertTrue(0 <= result.iloc[0]['logistic_probability'] <= 1)
        frame.loc[2, ['label_end', 'label_available_at']] = pd.NaT
        frame.loc[2, 'net_return'] = float('nan')
        result = fit_baselines(frame, ['factor'], '2026-01-04', '2026-01-05', '2026-01-07')
        self.assertEqual(result.index.tolist(), [2])
        frame.loc[0, 'feature_available_at'] = pd.Timestamp('2026-01-02')
        with self.assertRaises(ValueError):
            fit_baselines(frame, ['factor'], '2026-01-03', '2026-01-05', '2026-01-07')
        frame.loc[0, 'feature_available_at'] = frame.loc[0, 'signal_time']
        with self.assertRaises(ValueError):
            fit_baselines(frame, ['net_return'], '2026-01-03', '2026-01-05', '2026-01-07')
