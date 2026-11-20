import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

import pandas as pd

from core.factor_research_v5 import factor_diagnostics, compare_ledger_ablation


class FactorResearchTests(unittest.TestCase):
    def panel(self):
        rows = []
        for day in pd.bdate_range('2026-01-05', periods=3):
            for i in range(5):
                signal = day + pd.Timedelta(hours=14, minutes=50)
                rows.append({'code': str(i), 'signal_time': signal, 'feature_available_at': signal,
                             'label_end': signal + pd.Timedelta(days=2),
                             'label_available_at': signal + pd.Timedelta(days=2), 'net_return': i / 100,
                             'trend': i, 'reverse': -i})
        return pd.DataFrame(rows)

    def test_rank_ic_and_factor_correlation_have_defined_direction(self):
        result = factor_diagnostics(self.panel(), ['trend', 'reverse'], as_of='2026-01-12')
        summary = result['summary'].set_index('factor')
        self.assertAlmostEqual(summary.loc['trend', 'mean_rank_ic'], 1)
        self.assertAlmostEqual(summary.loc['reverse', 'mean_rank_ic'], -1)
        for value in result['daily_factor_correlations']['rank_correlation']:
            self.assertAlmostEqual(value, -1)
        self.assertTrue(summary['icir'].isna().all())

    def test_future_factor_and_duplicate_stock_day_are_rejected(self):
        frame = self.panel()
        frame.loc[0, 'feature_available_at'] = frame.loc[0, 'signal_time'] + pd.Timedelta(seconds=1)
        with self.assertRaises(ValueError):
            factor_diagnostics(frame, ['trend'], as_of='2026-01-12')
        frame = self.panel()
        with self.assertRaises(ValueError):
            factor_diagnostics(pd.concat([frame, frame.iloc[[0]]]), ['trend'], as_of='2026-01-12')
        with self.assertRaises(ValueError):
            factor_diagnostics(frame, ['net_return'], as_of='2026-01-12')
        frame.loc[1, 'signal_time'] += pd.Timedelta(minutes=1)
        with self.assertRaises(ValueError):
            factor_diagnostics(frame, ['trend'], as_of='2026-01-12')

    def test_labels_not_yet_available_are_excluded(self):
        frame = self.panel()
        result = factor_diagnostics(frame, ['trend'], as_of='2026-01-07 14:50')
        self.assertEqual(result['unavailable_labels_excluded'], 10)
        self.assertEqual(result['summary'].iloc[0]['valid_days'], 1)

    def test_delayed_exit_excludes_entire_supplied_day(self):
        frame = self.panel()
        frame.loc[0, 'label_end'] = pd.Timestamp('2026-01-13 10:00')
        frame.loc[0, 'label_available_at'] = pd.Timestamp('2026-01-13 10:00')
        result = factor_diagnostics(frame, ['trend'], as_of='2026-01-12')
        self.assertEqual(result['unavailable_labels_excluded'], 1)
        self.assertEqual(result['incomplete_cohort_days_excluded'], 1)
        self.assertEqual(result['mature_labels_excluded_with_incomplete_cohort'], 4)
        self.assertEqual(result['summary'].iloc[0]['valid_days'], 2)
        frame.loc[0, 'label_available_at'] = pd.Timestamp('2026-01-13 10:00')
        frame.loc[0, 'label_end'] = pd.Timestamp('2026-01-13 10:00')
        frame.loc[5, 'net_return'] = float('nan')
        result = factor_diagnostics(frame, ['trend'], as_of='2026-01-12')
        self.assertEqual(result['incomplete_cohort_days_excluded'], 2)
        frame.loc[10, ['label_end', 'label_available_at']] = pd.NaT
        frame.loc[10, 'net_return'] = float('nan')
        with self.assertRaisesRegex(ValueError, '没有完整成熟'):
            factor_diagnostics(frame, ['trend'], as_of='2026-01-12')
        frame['label_end'] = frame['label_end'].astype(object)
        frame.loc[10, 'label_end'] = 'invalid'
        with self.assertRaisesRegex(ValueError, '时间格式'):
            factor_diagnostics(frame, ['trend'], as_of='2026-01-12')

    def test_ablation_compares_only_aligned_complete_mark_dates(self):
        start = datetime(2026, 1, 1, 15)
        marks = [{'time': start + timedelta(days=i), 'equity': 100 + i} for i in range(20)]
        a = SimpleNamespace(initial_cash=100, marks=marks, orders={}, closed_lots=[], _is_trading_day=lambda day: True)
        b = SimpleNamespace(initial_cash=100, marks=list(marks), orders={}, closed_lots=[], _is_trading_day=lambda day: True)
        meta = {'data_source': 'fixture', 'data_hash': 'hash', 'execution_model': 'test', 'cost_model': 'test',
                'oos_start': start.date().isoformat(), 'oos_end': (start + timedelta(days=19)).date().isoformat()}
        kwargs = {'full_metadata': meta, 'ablated_metadata': meta, 'is_trading_day': lambda day: True, 'samples': 100}
        result = compare_ledger_ablation(a, b, **kwargs)
        self.assertEqual(result['mean_daily_difference'], 0)
        with self.assertRaisesRegex(ValueError, '起止日期'):
            compare_ledger_ablation(a, b, **{**kwargs, 'full_metadata': {**meta, 'oos_end': '2026-01-21'},
                                             'ablated_metadata': {**meta, 'oos_end': '2026-01-21'}})
        a.orders = {'late': SimpleNamespace(submitted_at=start + timedelta(days=21), fills=[], canceled_at=None)}
        with self.assertRaisesRegex(ValueError, '末次估值'):
            compare_ledger_ablation(a, b, **kwargs)
        a.orders = {}
        b.marks[-1] = {**b.marks[-1], 'time': start + timedelta(days=20)}
        with self.assertRaises(ValueError):
            compare_ledger_ablation(a, b, **kwargs)
        b.marks = list(marks)
        a.marks = [mark for i, mark in enumerate(marks) if i != 5]
        b.marks = list(a.marks)
        with self.assertRaises(ValueError):
            compare_ledger_ablation(a, b, **kwargs)
        with self.assertRaises(ValueError):
            compare_ledger_ablation(a, b, **{**kwargs, 'ablated_metadata': {**meta, 'cost_model': 'other'}})
