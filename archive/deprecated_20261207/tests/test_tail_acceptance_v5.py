# -*- coding: utf-8 -*-
"""core/tail_acceptance_v5.py 的回归用例。

钉住四件事：
1) 净隔夜收益用的是"今收买、次开卖"的完整成本乘数；
2) 带内选票按量比升序，带内只数不足时不投票；
3) research_gate 的通过/不通过被原样透出，时点核验默认不放行；
4) 报告能落盘再读回。
"""
import os
import shutil
import tempfile
import unittest

import numpy as np
import pandas as pd

from core.tail_acceptance_v5 import (
    GATE_WINDOW, POOL_MIN_AGE, POOL_MIN_AMT20, POOL_MIN_PRICE, POOL_MAX_ABS_RET1,
    POOL_MIN_SIZE, PRODUCTION_POOL, RANK_KEYS, RELAXED_POOL, REPORT_PREFIX, attach_scores,
    cost_factors, gate_states,
    evaluate_tail_acceptance as _evaluate_raw, lagged_factors, load_latest_report,
    net_overnight,
    pool_config, pool_note, prepared_frame as _prepared_raw, render_markdown, select_band,
    should_rerun, summarize, write_report,
)


def prepared_frame(panel, **kwargs):
    """合成面板一律用宽松池：生产池的 5000 万均额与 300 只门槛会把这 6 只票清空。"""
    kwargs.setdefault('pool', RELAXED_POOL)
    return _prepared_raw(panel, **kwargs)


def evaluate_tail_acceptance(panel, **kwargs):
    """合成面板默认关掉择时闸门：锯齿行情里的闸门开合由噪声决定，会把用例变成抛硬币。

    闸门本身由 TestTimingGate 专门验，那里用趋势面板把开合做成确定的。
    """
    kwargs.setdefault('pool', RELAXED_POOL)
    kwargs.setdefault('timing_gate', False)
    return _evaluate_raw(panel, **kwargs)

CODES = ('600001', '600002', '600003', '600004', '600005', '600006')


def _weekday_calendar(day):
    """合成面板用的是 bdate_range，按周一到周五当交易日即可。"""
    return pd.Timestamp(day).weekday() < 5


def _panel(days=70, start='2024-01-02', gap=1.0, amount_scale=1.0):
    """合成面板：价量锯齿保证非 ST 代理，成交额逐只递增，收益逐只递减。

    这样带内量比最小的那只（成交量最小）恰好是最赚的那只，判据可被真正检验。
    """
    dates = pd.bdate_range(start, periods=days)
    rows = []
    for index, day in enumerate(dates):
        for position, code in enumerate(CODES):
            close = 10.0 if index % 2 == 0 else 10.8
            rows.append({
                'code': code,
                'date': day.strftime('%Y-%m-%d'),
                'open': close * 1.001,
                'high': close * 1.03,
                'low': close * 0.97,
                'close': close,
                'volume': 1_000_000.0 * (position + 1),
                'amount': amount_scale * 10_000_000.0 * (position + 1),
                'ret_overnight': gap * (3 - position),
            })
    return pd.DataFrame(rows)


class TestPool(unittest.TestCase):
    def test_production_pool_matches_tail_pick_constants(self):
        """池条件必须与 scripts/tail_pick.py 的 POOL_* 逐项一致，否则验的不是同一条规则。"""
        self.assertEqual(POOL_MIN_AGE, 80)
        self.assertEqual(POOL_MIN_AMT20, 5e7)
        self.assertEqual(POOL_MIN_PRICE, 2.0)
        self.assertEqual(POOL_MAX_ABS_RET1, 0.095)
        self.assertEqual(POOL_MIN_SIZE, 300)
        self.assertEqual(pool_config()['min_age'], 80)

    def test_pool_config_rejects_nonpositive_size(self):
        with self.assertRaises(ValueError):
            pool_config({'min_size': 0})

    def test_pool_note_names_every_threshold(self):
        note = pool_note(pool_config())
        for token in ('80', '5000', '2.0', '9.5%', '300'):
            self.assertIn(token, note)

    def test_production_pool_drops_small_amounts(self):
        """均额 1000 万的合成面板在生产池下应当清空，宽松池下不空。"""
        frame = prepared_frame(_panel(), pool=RELAXED_POOL)
        self.assertGreater(len(frame), 0)
        with self.assertRaises(ValueError):
            prepared_frame(_panel(), pool=PRODUCTION_POOL)

    def test_pool_rank_is_computed_inside_pool(self):
        """分位必须在池内算：池内只留 4 只票时，每天的 rank 只能出现 4 个值。"""
        frame = prepared_frame(_panel(), pool=dict(RELAXED_POOL, min_amt20=2.5e7))
        per_day = frame.groupby('date').size()
        self.assertTrue((per_day == 4).all(), per_day.head())
        ranks = frame.groupby('date')['rank'].apply(
            lambda s: sorted(set(np.round(s.to_numpy(), 6))))
        for values in ranks:
            self.assertEqual(len(values), 4)


def _trend_panel(days=90, start='2024-01-02', rise_days=60, rise_step=0.004,
                 fall_step=-0.004, gap=1.0):
    """趋势面板：前 rise_days 个交易日等权上涨、之后等权下跌，用来驱动择时闸门。

    锯齿面板的等权净值在 1.0 附近来回，闸门开合由噪声决定；趋势面板把它做成确定的，
    才能断言「上涨段闸门开、下跌段闸门关」。
    """
    dates = pd.bdate_range(start, periods=days)
    rows = []
    levels = {code: 10.0 for code in CODES}
    for index, day in enumerate(dates):
        drift = rise_step if index < rise_days else fall_step
        for position, code in enumerate(CODES):
            levels[code] *= 1.0 + drift * (1.0 + 0.1 * position)
            close = levels[code]
            rows.append({
                'code': code,
                'date': day.strftime('%Y-%m-%d'),
                'open': close * 1.001,
                'high': close * 1.03,
                'low': close * 0.97,
                'close': close,
                'volume': 1_000_000.0 * (position + 1),
                'amount': 10_000_000.0 * (position + 1),
                'ret_overnight': gap * (3 - position),
            })
    return pd.DataFrame(rows)


class TestTimingGate(unittest.TestCase):
    """闸门必须复刻 scripts/tail_pick.py：全市场等权净值 vs 自身 20 日均线。"""

    def test_gate_window_matches_tail_pick(self):
        self.assertEqual(GATE_WINDOW, 20)

    def test_states_are_only_one_zero_or_nan(self):
        # 不能用 set 直接比：NaN != NaN，集合里永远匹配不上。
        values = np.unique(gate_states(_panel()).to_numpy(dtype='float64'))
        self.assertTrue(set(values[np.isfinite(values)].tolist()) <= {0.0, 1.0})
        self.assertGreater(int(np.isnan(values).sum()), 0)

    def test_states_are_nan_before_window_fills(self):
        values = gate_states(_trend_panel(), window=20).to_numpy(dtype='float64')
        self.assertTrue(np.isnan(values[:19]).all())
        self.assertTrue(np.isfinite(values[19:]).all())

    def test_rising_market_opens_and_falling_market_closes(self):
        rise = gate_states(_trend_panel(rise_days=200), window=20)
        self.assertGreater(float(np.nanmean(rise.to_numpy(dtype='float64')[25:])), 0.95)
        fall = gate_states(_trend_panel(rise_days=0), window=20)
        self.assertLess(float(np.nanmean(fall.to_numpy(dtype='float64')[25:])), 0.05)

    def test_invalid_window_raises(self):
        for window in (0, 1, 1.5, True):
            with self.assertRaises(ValueError):
                gate_states(_panel(), window=window)

    def test_disabled_gate_keeps_every_day_and_four_caveats(self):
        report = evaluate_tail_acceptance(_panel(gap=2.0), bands=(0.34,), band_pct=0.34,
                                          min_band=1, min_days=20,
                                          is_trading_day=_weekday_calendar)
        self.assertFalse(report['timing_gate']['enabled'])
        self.assertNotIn('days_open', report['timing_gate'])
        self.assertEqual(len(report['caveats']), 4)
        self.assertIn('未启用', render_markdown(report))

    def test_enabled_gate_records_counts_and_ungated_reference(self):
        panel = _trend_panel()
        report = evaluate_tail_acceptance(panel, bands=(0.34,), band_pct=0.34,
                                          min_band=1, min_days=20,
                                          is_trading_day=_weekday_calendar,
                                          timing_gate=True)
        timing = report['timing_gate']
        self.assertTrue(timing['enabled'])
        self.assertEqual(timing['days_open'] + timing['days_closed'] + timing['days_unknown'],
                         len(gate_states(panel)))
        self.assertGreater(timing['days_open'], 0)
        self.assertGreater(timing['days_closed'], 0)
        self.assertTrue(any('择时闸门' in item for item in report['caveats']))
        reference = timing['ungated_reference']['strategy']
        self.assertGreaterEqual(reference['n_days'], report['strategy']['n_days'])
        # 闸门关闭日不在序列里，是生产口径而不是数据缺失；日历校验必须认这一点。
        self.assertNotIn('交易日历未知或日收益序列缺失', report['gate']['reasons'])
        self.assertIn('calendar_note', timing)
        text = render_markdown(report)
        self.assertIn('择时闸门：', text)
        self.assertIn('不择时参考', text)

    def test_gate_that_never_opens_raises(self):
        with self.assertRaises(ValueError):
            evaluate_tail_acceptance(_trend_panel(rise_days=0), bands=(0.34,),
                                     band_pct=0.34, min_band=1, min_days=20,
                                     is_trading_day=_weekday_calendar, timing_gate=True)


class TestCosts(unittest.TestCase):
    def test_cost_factors_are_strictly_inside_unity(self):
        buy, sell = cost_factors()
        self.assertGreater(buy, 1.0)
        self.assertLess(sell, 1.0)
        self.assertAlmostEqual((1.0 - sell / buy) * 100.0, 0.3116, places=3)

    def test_net_overnight_deducts_round_trip(self):
        panel = _panel(days=5, gap=0.0)
        net = net_overnight(panel)
        buy, sell = cost_factors()
        self.assertAlmostEqual(float(net.iloc[0]), (sell / buy - 1.0) * 100.0, places=10)
        self.assertLess(float(net.iloc[0]), 0.0)

    def test_missing_column_raises(self):
        with self.assertRaises(ValueError):
            net_overnight(pd.DataFrame({'close': [1.0]}))


class TestPreparedFrame(unittest.TestCase):
    def setUp(self):
        self.frame = prepared_frame(_panel())

    def test_columns_and_finite(self):
        self.assertEqual(list(self.frame.columns),
                         ['code', 'date', 'ret', 'vr', 'amt20', 'rank'])
        self.assertTrue(np.isfinite(self.frame['ret']).all())
        self.assertTrue(np.isfinite(self.frame['vr']).all())

    def test_rank_is_monotone_in_amount(self):
        day = self.frame[self.frame['date'] == self.frame['date'].min()]
        ordered = day.sort_values('amt20')
        self.assertTrue(ordered['rank'].is_monotonic_increasing)
        self.assertLess(float(ordered['rank'].iloc[0]), 0.2)
        self.assertGreater(float(ordered['rank'].iloc[-1]), 0.8)

    def test_warmup_days_are_dropped(self):
        days = self.frame['date'].nunique()
        self.assertLess(days, 70)
        self.assertGreaterEqual(days, 55)

    def test_empty_panel_raises(self):
        with self.assertRaises(ValueError):
            prepared_frame(_panel(days=0))

    def test_mask_aligns_positionally_not_by_index_label(self):
        """面板 index 带空洞时，掩码必须按位置贴回，不能按标签 reindex。

        2026-12-06 真实面板（index 62..3023273 且不连续）就栽在这里：按标签
        reindex 全落空，掩码变成全 False 又被填充成「全不通过」，结果是可成交
        宇宙整个丢失、只剩少数错位行，把噪声做成 +0.40%/日 的显著正收益。
        """
        panel = _panel()
        shifted = panel.set_index(pd.Index(np.arange(1000, 1000 + len(panel))))
        base = prepared_frame(panel)
        other = prepared_frame(shifted)
        self.assertEqual(len(base), len(other))
        self.assertEqual(list(base['code']), list(other['code']))
        self.assertEqual(list(base['date']), list(other['date']))
        np.testing.assert_allclose(base['ret'].to_numpy(), other['ret'].to_numpy())


class TestSelectBand(unittest.TestCase):
    def setUp(self):
        self.frame = prepared_frame(_panel())

    def test_picks_are_inside_band_and_smallest_vr(self):
        picks, sizes = select_band(self.frame, band_pct=0.34, top_n=1, min_band=1)
        self.assertFalse(picks.empty)
        self.assertTrue((picks['rank'] < 0.34).all())
        day = picks['date'].iloc[0]
        same_day = self.frame[self.frame['date'] == day]
        self.assertLessEqual(float(picks['vr'].iloc[0]),
                             float(same_day['vr'].min()) + 1e-12)
        self.assertGreater(len(sizes), 0)

    def test_top_n_takes_more_than_one(self):
        one, _ = select_band(self.frame, band_pct=0.34, top_n=1, min_band=1)
        three, _ = select_band(self.frame, band_pct=0.34, top_n=3, min_band=1)
        self.assertGreater(len(three), len(one))

    def test_min_band_blocks_thin_days(self):
        picks, sizes = select_band(self.frame, band_pct=0.1, top_n=1, min_band=99)
        self.assertTrue(picks.empty)
        self.assertFalse((sizes >= 99).any())

    def test_invalid_arguments_raise(self):
        for kwargs in ({'band_pct': 0.0}, {'band_pct': 1.5}, {'top_n': 0},
                       {'top_n': 1.5}, {'min_band': 0}, {'rank_by': 'momentum'}):
            with self.assertRaises(ValueError):
                select_band(self.frame, **kwargs)

    def test_score_rank_requires_score_column(self):
        """没贴分数就按分数排序会静默选错票，必须显式报错。"""
        self.assertEqual(RANK_KEYS, ('vr', 'score'))
        with self.assertRaises(ValueError):
            select_band(self.frame, band_pct=0.34, top_n=1, min_band=1, rank_by='score')

    def test_score_rank_picks_highest_score_in_band(self):
        """带内按分数降序：选出来的必须是当日带内分数最高的那只。"""
        scored = self.frame.copy()
        # 用 rank 当分数（rank 越小分数越高），保证带内最高分与 vr 最小不是同一只
        scored['score'] = 1.0 - scored['rank'].to_numpy(dtype='float64')
        picks, _ = select_band(scored, band_pct=0.34, top_n=1, min_band=1,
                               rank_by='score')
        self.assertFalse(picks.empty)
        for _, row in picks.iterrows():
            same_day = scored[(scored['date'] == row['date'])
                              & (scored['rank'] < 0.34)]
            self.assertAlmostEqual(float(row['score']),
                                   float(same_day['score'].max()), places=12)

    def test_attach_scores_aligns_by_code_and_date(self):
        """按 (code, date) 对齐，故意打乱顺序也不能贴错。"""
        key = pd.MultiIndex.from_arrays([
            self.frame['code'].astype(str), pd.to_datetime(self.frame['date'])])
        scores = pd.Series(np.arange(len(self.frame), dtype='float64'), index=key)
        shuffled = scores.sample(frac=1.0, random_state=7)
        left = attach_scores(self.frame, scores)
        right = attach_scores(self.frame, shuffled)
        np.testing.assert_allclose(left['score'].to_numpy(),
                                   right['score'].to_numpy())
        self.assertTrue(np.isfinite(left['score']).all())

    def test_attach_scores_leaves_unmatched_as_nan(self):
        """贴不上的保持 NaN，绝不回填常数（回填会把缺因子伪装成中性）。"""
        key = pd.MultiIndex.from_arrays(
            [self.frame['code'].astype(str).head(3),
             pd.to_datetime(self.frame['date']).head(3)])
        scores = pd.Series([1.0, 2.0, 3.0], index=key)
        out = attach_scores(self.frame, scores)
        self.assertEqual(int(np.isfinite(out['score']).sum()), 3)
        self.assertTrue(out['score'].isna().sum() > 0)


class TestLaggedFactors(unittest.TestCase):
    def test_shift_stays_inside_each_code(self):
        """滞后必须在每只票内部做：整表 shift 会让 A 的末日值变成 B 的首日值。"""
        dates = list(pd.bdate_range('2024-01-02', periods=3).strftime('%Y-%m-%d'))
        panel = pd.DataFrame({
            'code': ['600001'] * 3 + ['600002'] * 3,
            'date': dates * 2,
            'liq_dev': [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
            'momentum': [10.0, 20.0, 30.0, 40.0, 50.0, 60.0],
        })
        out = lagged_factors(panel, ('liq_dev', 'momentum'), 1)
        values = out['liq_dev'].to_numpy(dtype='float64')
        self.assertTrue(np.isnan(values[0]))
        self.assertTrue(np.isnan(values[3]))
        np.testing.assert_allclose(values[1:3], [1.0, 2.0])
        np.testing.assert_allclose(values[4:6], [4.0, 5.0])
        np.testing.assert_allclose(out['momentum'].to_numpy(dtype='float64')[1:3],
                                   [10.0, 20.0])

    def test_nonpositive_lag_is_a_no_op(self):
        panel = pd.DataFrame({'code': ['600001', '600001'],
                              'liq_dev': [1.0, 2.0]})
        self.assertIs(lagged_factors(panel, ('liq_dev',), 0), panel)
        self.assertIs(lagged_factors(panel, ('liq_dev',), -3), panel)

    def test_unknown_keys_are_ignored(self):
        panel = pd.DataFrame({'code': ['600001', '600001'],
                              'liq_dev': [1.0, 2.0]})
        out = lagged_factors(panel, ('liq_dev', 'hot_theme'), 1)
        self.assertNotIn('hot_theme', out.columns)


class TestSummarize(unittest.TestCase):
    def test_empty_and_constant(self):
        self.assertEqual(summarize([])['n_days'], 0)
        stats = summarize(pd.Series([1.0, 1.0, 1.0],
                                    index=pd.bdate_range('2024-01-02', periods=3)))
        self.assertAlmostEqual(stats['mean_daily_pct'], 1.0, places=12)
        self.assertTrue(np.isnan(stats['t_stat']))


class TestScoreLag(unittest.TestCase):
    def _scored_panel(self):
        panel = _panel(gap=2.0)
        for name in ('liq_dev', 'momentum', 'reversal_20d', 'volatility',
                     'volume_price', 'vol_dev', 'technical'):
            panel[name] = 50.0
        return panel

    def test_score_lag_is_recorded_in_the_report(self):
        report = evaluate_tail_acceptance(
            self._scored_panel(), bands=(0.34, 0.5), band_pct=0.34, min_band=1,
            min_days=20, is_trading_day=_weekday_calendar,
            point_in_time_verified=True, rank_by='score', score_lag=1)
        self.assertEqual(report['score_lag'], 1)
        self.assertEqual(report['rank_by'], 'score')
        self.assertTrue(any('后移 1 根' in item for item in report['caveats']))
        self.assertIn('T-1', render_markdown(report))

    def test_negative_or_fractional_lag_raises(self):
        for lag in (-1, 1.5, 'x'):
            with self.assertRaises(ValueError):
                evaluate_tail_acceptance(
                    self._scored_panel(), bands=(0.34,), band_pct=0.34, min_band=1,
                    min_days=20, is_trading_day=_weekday_calendar,
                    rank_by='score', score_lag=lag)


class TestEvaluate(unittest.TestCase):
    def test_gate_fails_without_point_in_time_review(self):
        report = evaluate_tail_acceptance(_panel(gap=2.0), bands=(0.34, 0.5),
                                          band_pct=0.34, min_band=1, min_days=20,
                                          is_trading_day=_weekday_calendar)
        self.assertFalse(report['gate']['passed'])
        self.assertTrue(any('时点' in reason for reason in report['gate']['reasons']))

    def test_gate_passes_when_evidence_flags_are_true(self):
        report = evaluate_tail_acceptance(_panel(gap=2.0), bands=(0.34, 0.5),
                                          band_pct=0.34, min_band=1, min_days=20,
                                          is_trading_day=_weekday_calendar,
                                          point_in_time_verified=True)
        self.assertTrue(report['gate']['passed'],
                        msg=str(report['gate'].get('reasons')))

    def test_negative_edge_fails_the_gate(self):
        report = evaluate_tail_acceptance(_panel(gap=-3.0), bands=(0.34,),
                                          band_pct=0.34, min_band=1, min_days=20,
                                          is_trading_day=_weekday_calendar,
                                          point_in_time_verified=True)
        self.assertFalse(report['gate']['passed'])

    def test_empty_band_raises_instead_of_nat(self):
        with self.assertRaises(ValueError):
            evaluate_tail_acceptance(_panel(gap=2.0), bands=(0.15,), band_pct=0.15,
                                     min_band=1, min_days=20,
                                     is_trading_day=_weekday_calendar)

    def test_report_declares_costs_and_caveats(self):
        report = evaluate_tail_acceptance(_panel(gap=2.0), bands=(0.34,),
                                          band_pct=0.34, min_band=1, min_days=20,
                                          is_trading_day=_weekday_calendar)
        self.assertAlmostEqual(report['round_trip_pct'], 0.3116, places=3)
        self.assertEqual(len(report['caveats']), 4)
        self.assertIn('tradable_mask', report['universe'])
        self.assertIn('生产池', report['universe'])
        # 基准必须是池等权：报告要写清池条件，否则读者会把全市场当基准
        self.assertIn('池内', report['baseline_note'])
        # 合成面板用的是宽松池，池条件行必须如实写宽松后的阈值
        self.assertIn('池内 >= 1 只', report['pool_note'])
        self.assertEqual(report['pool'], dict(RELAXED_POOL))
        self.assertEqual(report['rank_by'], 'vr')
        self.assertIn('量比', report['rank_note'])


class TestArtifact(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.report = evaluate_tail_acceptance(
            _panel(gap=2.0), bands=(0.34, 0.5), band_pct=0.34, min_band=1,
            min_days=20, is_trading_day=_weekday_calendar, point_in_time_verified=True,
            oos_start='2024-01-02', oos_end='2024-04-05')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_markdown_contains_band_table_and_caveats(self):
        text = render_markdown(self.report)
        self.assertIn('带宽敏感度', text)
        self.assertIn('口径警示', text)
        self.assertIn('run_tail_acceptance.py', text)

    def test_roundtrip_and_prefix(self):
        json_path, md_path = write_report(self.report, self.tmp)
        self.assertTrue(os.path.exists(json_path))
        self.assertTrue(os.path.exists(md_path))
        loaded = load_latest_report(self.tmp)
        self.assertEqual(loaded['band_pct'], self.report['band_pct'])
        self.assertTrue(any(name.startswith(REPORT_PREFIX)
                            for name in os.listdir(self.tmp)))
        self.assertIsNone(load_latest_report(self.tmp, prefix='nothing_'))

    def test_should_rerun(self):
        self.assertEqual(should_rerun(None)[0], True)
        self.assertEqual(should_rerun(self.report)[0], False)
        self.assertEqual(should_rerun({'created_at': 'not-a-date'})[0], True)


if __name__ == '__main__':
    unittest.main()
