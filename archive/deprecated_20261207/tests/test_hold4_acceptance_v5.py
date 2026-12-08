# -*- coding: utf-8 -*-
"""core/hold4_acceptance_v5.py 的回归用例。

这些用例不读真实行情库：面板是合成的，只钉住三件事——
1) 权重归一与缺失因子重归一的口径；
2) 每日 top-N 选票与"全池等权"基准的算法；
3) research_gate 的通过/不通过确实被原样透出，报告能落盘再读回。
"""
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from core.hold4_acceptance_v5 import (
    EXCLUDED_PRODUCTION_KEYS, PROXY_KEYS, SPEC_NAME, by_year, daily_series,
    evaluate_hold4_acceptance, load_latest_report, normalize_weights,
    render_markdown, score_panel, should_rerun, summarize, tradable_frame,
    write_report,
)

CODES = ('600001', '600002', '600003', '600004', '600005')


def _weekday_calendar(day):
    """合成面板用的是 bdate_range，按周一到周五当交易日即可。"""
    return pd.Timestamp(day).weekday() < 5


def _panel(days=70, start='2024-01-02', pick_ret=5.0, other_ret=-1.0,
           trade=True, liq_dev=None):
    """合成面板：价格锯齿保证非 ST 代理，收益列直接给定。"""
    dates = pd.bdate_range(start, periods=days)
    liq_dev = liq_dev if liq_dev is not None else [10.0, 20.0, 30.0, 40.0, 50.0]
    rows = []
    for index, day in enumerate(dates):
        for position, code in enumerate(CODES):
            close = 10.0 if index % 2 == 0 else 10.8
            top = position == len(CODES) - 1
            rows.append({
                'code': code,
                'date': day.strftime('%Y-%m-%d'),
                'open': close * 1.001,
                'high': close * 1.03,
                'low': close * 0.97,
                'close': close,
                'volume': 1_000_000.0 + position,
                'amount': 10_000_000.0 + position,
                'ret_hold4d': (pick_ret if top else other_ret),
                'liq_dev': liq_dev[position] if trade else 50.0,
                'reversal_20d': 50.0,
                'vol_dev': 50.0,
                'volatility': 50.0,
                'momentum': 50.0,
                'technical': 50.0,
                'volume_price': 50.0,
            })
    return pd.DataFrame(rows)


class TestNormalizeWeights(unittest.TestCase):
    def test_drops_zero_negative_and_missing(self):
        weights = {'liq_dev': 0.14, 'reversal_20d': 0.10, 'volatility': 0.0,
                   'momentum': -0.02, 'hot_theme': 0.55}
        picked = normalize_weights(weights)
        self.assertEqual(set(picked), {'liq_dev', 'reversal_20d'})
        self.assertAlmostEqual(sum(picked.values()), 1.0, places=12)
        self.assertAlmostEqual(picked['liq_dev'] / picked['reversal_20d'], 1.4, places=12)

    def test_all_zero_raises(self):
        with self.assertRaises(ValueError):
            normalize_weights({'liq_dev': 0.0, 'momentum': -1.0})

    def test_non_numeric_is_ignored(self):
        picked = normalize_weights({'liq_dev': '0.2', 'momentum': 'abc'})
        self.assertEqual(set(picked), {'liq_dev'})
        self.assertAlmostEqual(picked['liq_dev'], 1.0, places=12)


class TestScorePanel(unittest.TestCase):
    def test_missing_factor_renormalizes_instead_of_neutral_fill(self):
        panel = pd.DataFrame({'liq_dev': [80.0, np.nan], 'momentum': [20.0, 20.0]})
        scores = score_panel(panel, {'liq_dev': 0.5, 'momentum': 0.5})
        self.assertAlmostEqual(scores[0], 50.0, places=12)
        # 第二行只有 momentum，权重全部让给它，得 20 而不是 (20+50)/2
        self.assertAlmostEqual(scores[1], 20.0, places=12)

    def test_all_missing_gives_nan(self):
        panel = pd.DataFrame({'liq_dev': [np.nan], 'momentum': [np.nan]})
        scores = score_panel(panel, {'liq_dev': 0.5, 'momentum': 0.5})
        self.assertTrue(np.isnan(scores[0]))


class TestDailySeries(unittest.TestCase):
    def test_top1_picks_highest_score_and_baseline_is_pool_mean(self):
        panel = _panel(days=30)
        strategy, baseline = daily_series(panel, {'liq_dev': 1.0}, top_n=1)
        # 最后一个交易日没有次日开盘，tradable_mask 会剔除，故 30 → 29
        self.assertEqual(len(strategy), 29)
        self.assertTrue(np.allclose(strategy.to_numpy(), 5.0))
        self.assertTrue(np.allclose(baseline.to_numpy(), (5.0 + 4 * -1.0) / 5))
        self.assertEqual(strategy.index[0], pd.Timestamp('2024-01-02'))

    def test_top3_averages_three_picks(self):
        panel = _panel(days=10)
        strategy, _ = daily_series(panel, {'liq_dev': 1.0}, top_n=3)
        expected = (5.0 + -1.0 + -1.0) / 3
        self.assertTrue(np.allclose(strategy.to_numpy(), expected))

    def test_invalid_top_n_raises(self):
        panel = _panel(days=5)
        for bad in (0, -1, 1.5, True):
            with self.assertRaises(ValueError):
                daily_series(panel, {'liq_dev': 1.0}, top_n=bad)

    def test_four_columns_with_scores(self):
        panel = _panel(days=10)
        frame = tradable_frame(panel, scores=score_panel(panel, {'liq_dev': 1.0}))
        self.assertEqual(list(frame.columns), ['code', 'date', 'ret', 'score'])
        self.assertTrue(pd.api.types.is_datetime64_any_dtype(frame['date']))

    def test_suspended_rows_are_dropped(self):
        panel = _panel(days=10)
        panel.loc[panel.index[:3], 'ret_hold4d'] = np.nan
        strategy, baseline = daily_series(panel, {'liq_dev': 1.0}, top_n=1)
        self.assertEqual(len(strategy), 9)  # 末行无次日开盘；其余每天仍有一只
        self.assertGreater(panel['ret_hold4d'].isna().sum(), 0)


class TestTradableFilter(unittest.TestCase):
    def test_limit_up_close_and_open_are_excluded(self):
        panel = _panel(days=40)
        mask = __import__('core.oos_validator', fromlist=['OOSValidator']).OOSValidator.tradable_mask(panel)
        self.assertGreater(int(mask.sum()), 0)
        # 把最后一行的收盘做成封板（close==high 且涨 8%）
        dirty = panel.copy()
        last = dirty.index[-1]
        dirty.loc[last, 'close'] = dirty.loc[last, 'high']
        dirty.loc[last, 'ret_hold4d'] = 5.0
        frame = tradable_frame(dirty)
        kept = frame[frame['code'] == dirty.loc[last, 'code']]
        self.assertNotIn(pd.Timestamp(dirty.loc[last, 'date']), set(kept['date']))


class TestEvaluateGate(unittest.TestCase):
    def test_clear_edge_passes(self):
        report = evaluate_hold4_acceptance(
            _panel(days=70), weights={'liq_dev': 1.0},
            is_trading_day=_weekday_calendar)
        self.assertEqual(report['spec_name'], SPEC_NAME)
        self.assertTrue(report['gate']['passed'], report['gate']['reasons'])
        self.assertEqual(report['gate']['reasons'], [])
        self.assertGreater(report['gate']['comparison']['ci_low'], 0)
        self.assertAlmostEqual(report['strategy']['mean_daily_pct'], 5.0, places=9)
        self.assertEqual(report['observations'], 69)
        self.assertEqual(report['excluded_production_keys'], list(EXCLUDED_PRODUCTION_KEYS))

    def test_flat_edge_fails_with_reasons(self):
        report = evaluate_hold4_acceptance(
            _panel(days=70, pick_ret=-1.0, other_ret=-1.0), weights={'liq_dev': 1.0},
            is_trading_day=_weekday_calendar)
        self.assertFalse(report['gate']['passed'])
        reasons = ' '.join(report['gate']['reasons'])
        self.assertIn('日净收益期望非正', reasons)

    def test_short_sample_fails_before_bootstrap(self):
        report = evaluate_hold4_acceptance(
            _panel(days=20), weights={'liq_dev': 1.0}, is_trading_day=_weekday_calendar)
        self.assertFalse(report['gate']['passed'])
        self.assertIn('样本外交易日不足', ' '.join(report['gate']['reasons']))

    def test_requires_explicit_weights(self):
        with self.assertRaises(ValueError):
            evaluate_hold4_acceptance(_panel(days=70))

    def test_declared_window_must_match_series(self):
        report = evaluate_hold4_acceptance(
            _panel(days=70), weights={'liq_dev': 1.0}, is_trading_day=_weekday_calendar,
            oos_start='2024-01-02', oos_end='2024-03-01')
        self.assertFalse(report['gate']['passed'])
        self.assertIn('未覆盖声明的样本外起止日期', ' '.join(report['gate']['reasons']))


class TestSummaries(unittest.TestCase):
    def test_summarize_and_by_year(self):
        index = pd.DatetimeIndex(['2024-12-30', '2024-12-31', '2025-01-02'])
        series = pd.Series([1.0, 3.0, -1.0], index=index)
        stats = summarize(series)
        self.assertEqual(stats['n_days'], 3)
        self.assertAlmostEqual(stats['mean_daily_pct'], 1.0, places=12)
        self.assertAlmostEqual(stats['median_daily_pct'], 1.0, places=12)
        self.assertAlmostEqual(stats['cum_pct'], 3.0, places=12)
        years = by_year(series)
        self.assertEqual(sorted(years), ['2024', '2025'])
        self.assertAlmostEqual(years['2024']['mean_daily_pct'], 2.0, places=12)

    def test_empty_sample(self):
        self.assertEqual(summarize(np.array([])), {'n_days': 0})


class TestReportIO(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='hold4_')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_markdown_contains_numbers_and_caveat(self):
        report = evaluate_hold4_acceptance(
            _panel(days=70), weights={'liq_dev': 1.0},
            is_trading_day=_weekday_calendar)
        text = render_markdown(report)
        self.assertIn('尾盘产品口径样本外验收', text)
        self.assertIn('门禁：**通过**', text)
        self.assertIn('hot_theme', text)  # 必须声明被排除的生产因子
        self.assertIn('2024', text)
        self.assertIn('run_hold4_acceptance.py', text)

    def test_write_then_load_latest(self):
        report = evaluate_hold4_acceptance(
            _panel(days=70), weights={'liq_dev': 1.0},
            is_trading_day=_weekday_calendar)
        json_path, md_path = write_report(report, self.tmp)
        self.assertTrue(os.path.exists(json_path))
        self.assertTrue(os.path.exists(md_path))
        with open(json_path, 'r', encoding='utf-8') as stream:
            self.assertEqual(json.load(stream)['spec_name'], SPEC_NAME)
        loaded = load_latest_report(self.tmp)
        self.assertEqual(loaded['oos_start'], report['oos_start'])
        self.assertEqual(loaded['gate']['passed'], True)

    def test_missing_dir_returns_none(self):
        self.assertIsNone(load_latest_report(os.path.join(self.tmp, 'nope')))
        self.assertIsNone(load_latest_report(self.tmp))


class TestShouldRerun(unittest.TestCase):
    def test_no_report_triggers(self):
        self.assertEqual(should_rerun(None), (True, '没有历史验收报告'))

    def test_fresh_report_does_not_trigger(self):
        report = {'created_at': datetime.now().isoformat(timespec='seconds')}
        rerun, why = should_rerun(report)
        self.assertFalse(rerun)
        self.assertIn('0 天前', why)

    def test_stale_report_triggers(self):
        old = (datetime.now() - timedelta(days=30)).isoformat(timespec='seconds')
        rerun, why = should_rerun({'created_at': old})
        self.assertTrue(rerun)
        self.assertIn('30 天未更新', why)

    def test_drift_alert_triggers(self):
        fresh = {'created_at': datetime.now().isoformat(timespec='seconds')}
        self.assertTrue(should_rerun(fresh, drift_verdict='ALERT')[0])
        self.assertTrue(should_rerun(fresh, drift_verdict='WATCH')[0])
        self.assertFalse(should_rerun(fresh, drift_verdict='OK')[0])

    def test_unparsable_timestamp_triggers(self):
        self.assertTrue(should_rerun({'created_at': 'not-a-time'})[0])


if __name__ == '__main__':
    unittest.main()
