import unittest
import pandas as pd
from core.research_gate import compare_candidate


class ResearchGateTests(unittest.TestCase):
    def test_missing_evidence_or_short_sample_cannot_pass(self):
        dates = pd.bdate_range('2026-01-01', periods=20)
        result = compare_candidate([0.01] * 20, [0] * 20, dates,
                                   execution_verified=False, point_in_time_verified=True)
        self.assertFalse(result['passed'])
        self.assertIn('样本外交易日不足', result['reasons'])

    def test_identical_baseline_does_not_pass(self):
        dates = pd.bdate_range('2026-01-01', periods=60)
        result = compare_candidate([0.001] * 60, [0.001] * 60, dates,
                                   execution_verified=True, point_in_time_verified=True)
        self.assertFalse(result['passed'])

    def test_positive_candidate_cannot_pass_without_complete_calendar(self):
        dates = pd.bdate_range('2026-01-01', periods=61)
        kwargs = {'execution_verified': True, 'point_in_time_verified': True}
        missing_calendar = compare_candidate([.01] * 61, [0] * 61, dates, **kwargs)
        self.assertFalse(missing_calendar['passed'])
        self.assertIn('交易日历覆盖未核验', missing_calendar['reasons'])
        broken = dates.delete(30)
        result = compare_candidate([.01] * 60, [0] * 60, broken,
                                   is_trading_day=lambda day: day.weekday() < 5, **kwargs)
        self.assertFalse(result['passed'])
        self.assertIn('交易日历未知或日收益序列缺失', result['reasons'])

    def test_positive_comparison_requires_declared_complete_oos_boundaries(self):
        dates = pd.bdate_range('2026-01-05', periods=61)
        kwargs = {'execution_verified': True, 'point_in_time_verified': True,
                  'is_trading_day': lambda day: day.weekday() < 5}
        missing = compare_candidate([.01] * 61, [0] * 61, dates, **kwargs)
        self.assertFalse(missing['passed'])
        self.assertIn('缺少有效的样本外起止交易日声明', missing['reasons'])
        complete = compare_candidate([.01] * 61, [0] * 61, dates,
                                     oos_start=dates[0], oos_end=dates[-1], **kwargs)
        self.assertTrue(complete['passed'])
        truncated = compare_candidate([.01] * 60, [0] * 60, dates[1:],
                                      oos_start=dates[0], oos_end=dates[-1], **kwargs)
        self.assertFalse(truncated['passed'])
        self.assertIn('日收益序列未覆盖声明的样本外起止日期', truncated['reasons'])
        invalid = compare_candidate([.01] * 61, [0] * 61, dates,
                                    oos_start='2026-01-05 14:50', oos_end=dates[-1], **kwargs)
        self.assertFalse(invalid['passed'])
