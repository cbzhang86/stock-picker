import math
import tempfile
from pathlib import Path
import unittest
import numpy as np
import pandas as pd
from scripts.multiple_testing import (annualized_sharpe, deflated_sharpe_ratio,
    expected_max_sharpe, kurtosis, psr, skewness, pbo_cscv, run_audit)


class DsrFrequencyTests(unittest.TestCase):
    def test_benchmark_and_candidate_use_same_frequency(self):
        rng = np.random.default_rng(8)
        returns = rng.normal(.001, .01, 252)
        trial_sharpes = [0.1, 0.5, 1.0, 1.5, 2.0]
        actual = deflated_sharpe_ratio(returns, trial_sharpes)
        annual_benchmark = expected_max_sharpe(len(trial_sharpes), np.var(trial_sharpes, ddof=1))
        expected = psr(annualized_sharpe(returns), len(returns), benchmark_sr=annual_benchmark,
                       skew=skewness(returns), kurt=kurtosis(returns))
        self.assertAlmostEqual(actual['benchmark_sr'], annual_benchmark, places=4)
        self.assertAlmostEqual(actual['dsr'], expected, places=4)

    def test_missing_returns_do_not_inflate_sample_count(self):
        returns = np.array([.01, -.02, .03, -.01, .02])
        padded = np.concatenate([returns, np.full(100, np.nan)])
        original = deflated_sharpe_ratio(returns, [0, 1])
        result = deflated_sharpe_ratio(padded, [0, 1])
        self.assertEqual(original['dsr'], result['dsr'])
        self.assertEqual(result['n_obs'], 5)
        self.assertEqual(result['n_missing'], 100)
        self.assertIsNone(deflated_sharpe_ratio(np.ones(10), [0, 1])['dsr'])

    def test_missing_oos_winner_does_not_count_as_success(self):
        matrix = np.array([[1, 0, -1], [2, 1, 0], [1, -1, 1], [2, 0, 0],
                           [np.nan, 1, 0], [np.nan, 2, 1],
                           [np.nan, 1, -1], [np.nan, 2, 0]], dtype=float)
        result = pbo_cscv(matrix, n_splits=2)
        self.assertIsNone(result['pbo'])
        self.assertEqual(result['n_combinations'], 0)

    def test_undefined_trial_cannot_be_silently_omitted(self):
        matrix = np.column_stack([np.arange(8), np.ones(8), np.arange(8)[::-1]])
        result = pbo_cscv(matrix, n_splits=2)
        # A zero-variance trial is undefined in each split and must not be
        # treated as if all strategies had been fairly ranked.
        self.assertIsNone(result['pbo'])

    def test_tied_training_winner_is_not_selected_by_column_order(self):
        series = np.array([.01, -.01, .02, -.02, .03, -.01, .01, -.03])
        matrix = np.column_stack([series, series, series])
        result = pbo_cscv(matrix, n_splits=2)
        self.assertIsNone(result['pbo'])
        self.assertIn('并列', result['note'])

    def test_return_unit_is_never_guessed_from_magnitude(self):
        rng = np.random.default_rng(9)
        frame = pd.DataFrame(rng.normal(.01, .02, size=(40, 3)), columns=['a', 'b', 'c'])
        frame.insert(0, 'date', pd.bdate_range('2026-01-01', periods=40).strftime('%Y-%m-%d'))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'trials.csv'
            frame.to_csv(path, index=False)
            unknown = run_audit(str(path), n_splits=4)
            declared = run_audit(str(path), n_splits=4, return_unit='decimal')
            self.assertIn('未声明', unknown['return_unit'])
            self.assertEqual(declared['return_unit'], 'decimal(用户声明)')
            self.assertEqual(unknown['trial_sharpes'], declared['trial_sharpes'])
            frame.loc[1, 'date'] = frame.loc[0, 'date']
            frame.to_csv(path, index=False)
            with self.assertRaises(ValueError):
                run_audit(str(path), n_splits=4)

    def test_incomplete_trial_matrix_cannot_claim_complete_dsr_or_winner(self):
        rng = np.random.default_rng(19)
        frame = pd.DataFrame(rng.normal(.001, .01, size=(40, 3)), columns=['a', 'b', 'c'])
        frame.insert(0, 'date', pd.bdate_range('2026-01-01', periods=40).strftime('%Y-%m-%d'))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'trials.csv'
            frame.loc[0, 'a'] = np.nan
            frame.to_csv(path, index=False)
            result = run_audit(str(path), n_splits=4, return_unit='decimal')
            self.assertIsNone(result['best_trial'])
            self.assertIsNone(result['dsr']['dsr'])
            self.assertIsNone(result['pbo']['pbo'])
            frame.loc[0, 'a'] = .001
            frame['c'] = .01
            frame.to_csv(path, index=False)
            result = run_audit(str(path), n_splits=4, return_unit='decimal')
            self.assertIsNone(result['best_trial'])
            self.assertIsNone(result['dsr']['dsr'])
