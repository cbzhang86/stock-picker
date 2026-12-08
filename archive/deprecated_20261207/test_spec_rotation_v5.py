# -*- coding: utf-8 -*-
"""core/spec_rotation_v5.py 的回归用例。

钉住四件事：
1) 三条判据同时成立才提案，缺一条就 keep；
2) 提案层绝不写权重文件，只产出 advisory 文本；
3) 提案能落盘再读回；
4) 候选集是固定枚举，不是运行时网格。
"""
import os
import tempfile
import shutil
import unittest

import numpy as np
import pandas as pd

from core.spec_rotation_v5 import (
    CANDIDATE_SPECS, INCUMBENT, PROPOSAL_PREFIX, _excess_ci, build_proposal,
    decide, evaluate_specs, load_proposal, load_latest_proposal,
    render_proposal_markdown, summarize_proposal, write_proposal,
)


def _panel(days=80, start='2024-01-02'):
    """三只票：A 高 liq_dev + 高收益，B 高 reversal_20d + 亏损，C 中性。

    这样 liq_dev_only 与 reversal_only 会选出不同的票，判据可以真正被检验。
    """
    dates = pd.bdate_range(start, periods=days)
    profiles = [
        # liq_dev_only 选中 600001；在任规格与 equal_weight 选中 600003
        ('600001', {'liq_dev': 100.0, 'reversal_20d': 0.0, 'vol_dev': 0.0}, 5.0),
        ('600002', {'liq_dev': 30.0, 'reversal_20d': 100.0}, -1.0),
        ('600003', {'liq_dev': 50.0, 'reversal_20d': 50.0, 'vol_dev': 100.0}, 0.5),
    ]
    rows = []
    for index, day in enumerate(dates):
        for code, factors, ret in profiles:
            close = 10.0 if index % 2 == 0 else 10.8
            row = {
                'code': code,
                'date': day.strftime('%Y-%m-%d'),
                'open': close * 1.001,
                'high': close * 1.03,
                'low': close * 0.97,
                'close': close,
                'volume': 1_000_000.0,
                'amount': 10_000_000.0,
                'ret_hold4d': ret,
            }
            for key in ('liq_dev', 'reversal_20d', 'vol_dev', 'volatility',
                        'momentum', 'technical', 'volume_price'):
                row[key] = factors.get(key, 50.0)
            rows.append(row)
    return pd.DataFrame(rows)


class TestExcessCi(unittest.TestCase):
    def test_short_overlap_returns_none(self):
        left = pd.Series([1.0] * 10, index=pd.bdate_range('2024-01-02', periods=10))
        right = pd.Series([0.0] * 10, index=left.index)
        self.assertIsNone(_excess_ci(left, right))

    def test_disjoint_returns_none(self):
        left = pd.Series([1.0] * 40, index=pd.bdate_range('2024-01-02', periods=40))
        right = pd.Series([0.0] * 40, index=pd.bdate_range('2025-01-02', periods=40))
        self.assertIsNone(_excess_ci(left, right))


class TestEvaluateSpecs(unittest.TestCase):
    def setUp(self):
        self.result = evaluate_specs(_panel(), samples=400, seed=0)

    def test_reports_baseline_and_every_spec(self):
        self.assertEqual(set(self.result['specs'][0]), {'name', 'weights', 'stats',
                                                        'vs_baseline', 'vs_incumbent'})
        self.assertEqual({row['name'] for row in self.result['specs']},
                         set(CANDIDATE_SPECS))
        self.assertGreater(self.result['baseline']['n_days'], 0)

    def test_incumbent_has_no_self_comparison(self):
        row = [r for r in self.result['specs'] if r['name'] == INCUMBENT][0]
        self.assertIsNone(row['vs_incumbent'])

    def test_liq_dev_only_beats_reversal_only(self):
        by_name = {row['name']: row for row in self.result['specs']}
        self.assertGreater(by_name['liq_dev_only']['stats']['mean_daily_pct'],
                           by_name['reversal_only']['stats']['mean_daily_pct'])
        self.assertAlmostEqual(by_name['liq_dev_only']['stats']['mean_daily_pct'], 5.0,
                               places=8)

    def test_empty_specs_raises(self):
        with self.assertRaises(ValueError):
            evaluate_specs(_panel(), specs={})


class TestDecide(unittest.TestCase):
    def setUp(self):
        self.result = evaluate_specs(_panel(), samples=400, seed=0)

    def test_strong_candidate_is_proposed(self):
        decision = decide(self.result, min_days=60)
        self.assertEqual(decision['action'], 'propose_promotion')
        self.assertEqual(decision['candidate'], 'liq_dev_only')
        self.assertIn('选择偏差', decision['multiple_testing_note'])
        self.assertIn('不会写', decision['note'])

    def test_min_days_blocks_everything(self):
        decision = decide(self.result, min_days=10_000)
        self.assertEqual(decision['action'], 'keep')
        self.assertTrue(any('少于' in reason for reason in decision['reasons']))

    def test_negative_candidate_stays_keep(self):
        panel = _panel()
        for code, ret in (('600001', -5.0), ('600002', -1.0), ('600003', -0.5)):
            panel.loc[panel['code'] == code, 'ret_hold4d'] = ret
        result = evaluate_specs(panel, samples=400, seed=0)
        decision = decide(result, min_days=60)
        self.assertEqual(decision['action'], 'keep')
        self.assertTrue(any('非正' in reason for reason in decision['reasons']))

    def test_no_edge_ties_stay_keep(self):
        panel = _panel()
        panel['ret_hold4d'] = 1.0
        result = evaluate_specs(panel, samples=400, seed=0)
        decision = decide(result, min_days=60)
        self.assertEqual(decision['action'], 'keep')
        self.assertTrue(decision['reasons'])


class TestProposalArtifact(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        result = evaluate_specs(_panel(), samples=400, seed=0)
        decision = decide(result, min_days=60)
        self.proposal = build_proposal(result, decision, oos_start='2024-01-02',
                                       oos_end='2024-04-22', top_n=1)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_markdown_declares_advisory_and_next_steps(self):
        text = render_proposal_markdown(self.proposal)
        self.assertIn('advisory', text)
        self.assertIn('liq_dev_only', text)
        self.assertIn('run_hold4_acceptance.py', text)
        self.assertNotIn('None', text.split('|')[1])

    def test_roundtrip(self):
        json_path, md_path = write_proposal(self.proposal, self.tmp)
        self.assertTrue(os.path.exists(json_path))
        self.assertTrue(os.path.exists(md_path))
        loaded = load_latest_proposal(self.tmp)
        self.assertEqual(loaded['decision']['action'],
                         self.proposal['decision']['action'])

    def test_prefix_is_respected(self):
        write_proposal(self.proposal, self.tmp)
        self.assertTrue(any(name.startswith(PROPOSAL_PREFIX)
                            for name in os.listdir(self.tmp)))
        self.assertIsNone(load_latest_proposal(self.tmp, prefix='nothing_'))

    def test_load_proposal_is_alias_of_latest(self):
        write_proposal(self.proposal, self.tmp)
        self.assertEqual(load_proposal(self.tmp)['decision']['action'],
                         self.proposal['decision']['action'])
        self.assertIsNone(load_proposal(self.tmp, prefix='nothing_'))

    def test_summary_is_one_line_and_names_the_decision(self):
        text = summarize_proposal(self.proposal)
        self.assertNotIn('\n', text)
        self.assertIsInstance(text, str)
        self.assertTrue(len(text) > 0)
        if self.proposal['decision']['action'] == 'propose_promotion':
            self.assertIn(self.proposal['decision']['candidate'], text)
            self.assertIn('提案换规格', text)
        else:
            self.assertIn('保持现有权重', text)


if __name__ == '__main__':
    unittest.main()
