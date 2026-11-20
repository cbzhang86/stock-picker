import unittest
import pandas as pd
from core.pit_validation import forward_split, forward_prediction_split, walk_forward, train_validation_test_split


class ForwardSplitTests(unittest.TestCase):
    def test_prediction_uses_all_test_rows_and_purges_incomplete_training_day(self):
        frame = pd.DataFrame({'signal_time': ['2026-01-01', '2026-01-01', '2026-01-02', '2026-01-05', '2026-01-05'],
                              'label_end': ['2026-01-02', '2026-01-05', '2026-01-03', None, '2026-01-09'],
                              'label_available_at': ['2026-01-02', '2026-01-05', '2026-01-03', None, '2026-01-09'],
                              'net_return': [0.01, -0.01, 0.02, None, -0.02]})
        train, test = forward_prediction_split(frame, '2026-01-04', '2026-01-05', '2026-01-07')
        self.assertEqual(train.index.tolist(), [2])
        self.assertEqual(test.index.tolist(), [3, 4])

    def test_overlapping_labels_and_embargo_are_excluded(self):
        frame = pd.DataFrame({'signal_time': ['2026-01-01', '2026-01-02', '2026-01-04', '2026-01-05'],
                              'label_end': ['2026-01-02', '2026-01-05', '2026-01-06', '2026-01-06'],
                              'label_available_at': ['2026-01-02', '2026-01-05', '2026-01-06', '2026-01-06']})
        train, test = forward_split(frame, '2026-01-03', '2026-01-05', '2026-01-07')
        self.assertEqual(train['signal_time'].tolist(), ['2026-01-01'])
        self.assertEqual(test['signal_time'].tolist(), ['2026-01-05'])

    def test_incomplete_labels_fail_closed(self):
        frame = pd.DataFrame({'signal_time': ['2026-01-01', '2026-01-05'],
                              'label_end': [None, '2026-01-06'], 'label_available_at': [None, '2026-01-06']})
        with self.assertRaises(ValueError):
            forward_split(frame, '2026-01-03', '2026-01-05', '2026-01-07')

    def test_forward_split_excludes_whole_days_with_immature_labels(self):
        frame = pd.DataFrame({
            'signal_time': ['2026-01-01', '2026-01-01', '2026-01-02',
                            '2026-01-05', '2026-01-05', '2026-01-06'],
            'label_end': ['2026-01-02', '2026-01-04', '2026-01-03',
                          '2026-01-06', '2026-01-09', '2026-01-07'],
            'label_available_at': ['2026-01-02', '2026-01-04', '2026-01-03',
                                   '2026-01-06', '2026-01-09', '2026-01-07'],
            'net_return': [.01, -.01, .02, .01, -.02, .03]})
        train, test = forward_split(frame, '2026-01-04', '2026-01-05', '2026-01-08')
        self.assertEqual(train.index.tolist(), [2])
        self.assertEqual(test.index.tolist(), [5])
        frame.loc[2, 'net_return'] = float('inf')
        with self.assertRaises(ValueError):
            forward_split(frame, '2026-01-04', '2026-01-05', '2026-01-08')

    def test_training_cannot_use_labels_maturing_during_embargo(self):
        frame = pd.DataFrame({'signal_time': ['2026-01-01', '2026-01-02', '2026-01-05'],
                              'label_end': ['2026-01-02', '2026-01-02', '2026-01-06'],
                              'label_available_at': ['2026-01-02', '2026-01-04', '2026-01-06']})
        train, _ = forward_split(frame, '2026-01-03', '2026-01-05', '2026-01-07')
        self.assertEqual(train['signal_time'].tolist(), ['2026-01-01'])
        with self.assertRaises(ValueError):
            forward_split(frame.drop(columns='label_available_at'), '2026-01-03', '2026-01-05', '2026-01-07')

    def test_walk_forward_rejects_overlapping_test_windows(self):
        frame = pd.DataFrame({'signal_time': ['2026-01-01', '2026-01-05', '2026-01-08'],
                              'label_end': ['2026-01-02', '2026-01-06', '2026-01-09'],
                              'label_available_at': ['2026-01-02', '2026-01-06', '2026-01-09']})
        folds = [('2026-01-03', '2026-01-05', '2026-01-07'),
                 ('2026-01-07', '2026-01-06', '2026-01-10')]
        with self.assertRaises(ValueError):
            list(walk_forward(frame, folds))

    def test_walk_forward_rejects_backward_training_cutoff(self):
        frame = pd.DataFrame({'signal_time': ['2026-01-01', '2026-01-05', '2026-01-08'],
                              'label_end': ['2026-01-02', '2026-01-06', '2026-01-09'],
                              'label_available_at': ['2026-01-02', '2026-01-06', '2026-01-09']})
        folds = [('2026-01-04', '2026-01-05', '2026-01-07'),
                 ('2026-01-03', '2026-01-08', '2026-01-10')]
        with self.assertRaises(ValueError):
            list(walk_forward(frame, folds))

    def test_three_way_split_respects_label_availability_and_gaps(self):
        frame = pd.DataFrame({'signal_time': ['2026-01-01', '2026-01-02', '2026-01-05', '2026-01-08'],
                              'label_end': ['2026-01-02', '2026-01-02', '2026-01-06', '2026-01-09'],
                              'label_available_at': ['2026-01-02', '2026-01-04', '2026-01-06', '2026-01-09']})
        train, validation, test = train_validation_test_split(frame, train_end='2026-01-03',
            validation_start='2026-01-05', validation_end='2026-01-07', test_start='2026-01-08', test_end='2026-01-10')
        self.assertEqual(train['signal_time'].tolist(), ['2026-01-01'])
        self.assertEqual(validation['signal_time'].tolist(), ['2026-01-05'])
        self.assertEqual(test['signal_time'].tolist(), ['2026-01-08'])
        with self.assertRaises(ValueError):
            train_validation_test_split(frame, train_end='2026-01-03', validation_start='2026-01-05',
                                        validation_end='2026-01-09', test_start='2026-01-08', test_end='2026-01-10')
