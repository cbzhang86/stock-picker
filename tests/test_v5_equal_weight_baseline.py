import unittest
import pandas as pd
from core.equal_weight_baseline_v5 import score_equal_weight


class EqualWeightTests(unittest.TestCase):
    def test_scores_use_simultaneously_available_complete_cross_section(self):
        frame = pd.DataFrame({'code': ['1', '2', '3'],
                              'signal_time': ['2026-11-10 14:50'] * 3,
                              'feature_available_at': ['2026-11-10 14:49'] * 3,
                              'trend': [1, 2, 100], 'risk': [2, 1, None]})
        result = score_equal_weight(frame, {'trend': 1, 'risk': -1})
        self.assertEqual(result.iloc[:2].tolist(), [0.5, 1.0])
        self.assertTrue(pd.isna(result.iloc[2]))
        frame.loc[0, 'feature_available_at'] = '2026-11-10 14:51'
        with self.assertRaises(ValueError):
            score_equal_weight(frame, {'trend': 1})

    def test_label_cannot_be_used_as_a_factor(self):
        frame = pd.DataFrame({'code': ['1'], 'signal_time': ['2026-11-10'],
                              'feature_available_at': ['2026-11-10'], 'net_return': [1]})
        with self.assertRaises(ValueError):
            score_equal_weight(frame, {'net_return': 1})
