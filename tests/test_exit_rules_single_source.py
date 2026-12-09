# -*- coding: utf-8 -*-
"""升级②守卫：长线退出规则单一来源，且所有历史文案逐字不变。"""

import math
import unittest

from core import exit_rules
from core.scoring_model import ScoringModel
from strategies.long_term import LongTermStrategy


class ExitRulesSingleSourceTests(unittest.TestCase):

    def test_defaults_match_legacy_long_term_constants(self):
        self.assertEqual(exit_rules.DEFAULT_TAKE_PROFIT, 0.15)
        self.assertEqual(exit_rules.DEFAULT_STOP_LOSS, -0.08)
        self.assertEqual(exit_rules.DEFAULT_MIN_HOLD_MONTHS, 3)
        self.assertEqual(exit_rules.DEFAULT_MAX_HOLD_MONTHS, 6)
        self.assertEqual(exit_rules.DEFAULT_HOLD_ADVICE,
                         "建议按月跟踪北向资金变化和季报业绩")

    def test_normalize_defaults_and_non_finite_fallback(self):
        self.assertEqual(exit_rules.normalize(), (0.15, -0.08, 3, 6))
        for bad in (None, float('nan'), float('inf'), float('-inf'), 'x', True):
            self.assertEqual(exit_rules.normalize(bad, bad, bad, bad),
                             (0.15, -0.08, 3, 6), f'bad={bad!r}')
        self.assertEqual(exit_rules.normalize(0.2, -0.1, 4, 8), (0.2, -0.1, 4, 8))

    def test_describe_is_byte_identical_to_legacy_text(self):
        for p in (0, 10.37, 100, 1234.567):
            legacy = (f"中长期配置价值。"
                      f"目标{p * 1.15:.2f}（+15%），止损{p * 0.92:.2f}（-8%）。")
            self.assertEqual(exit_rules.describe(p), legacy)
        # 非有限价格按历史 price=0 输出，不抛异常
        self.assertEqual(exit_rules.describe(float('nan')), exit_rules.describe(0))
        self.assertEqual(exit_rules.describe(None), exit_rules.describe(0))

    def test_hold_range_and_advice_are_byte_identical(self):
        self.assertEqual(exit_rules.hold_range(), "3-6")
        self.assertEqual(exit_rules.hold_range(4, 8), "4-8")
        self.assertEqual(exit_rules.hold_advice(),
                         ("3-6个月", "建议按月跟踪北向资金变化和季报业绩"))
        self.assertEqual(exit_rules.hold_advice(None, None), exit_rules.hold_advice())

    def test_scoring_model_long_paths_use_exit_rules(self):
        model = object.__new__(ScoringModel)
        model.sell_config = {}
        stock = {'price': 10.37}
        # 两条长线生产路径均与历史硬编码文案/数值逐字一致
        self.assertTrue(model._generate_reasoning(stock, {}, 'long')
                        .endswith(exit_rules.describe(10.37)))
        tp, sl, _, _ = exit_rules.normalize()
        self.assertAlmostEqual(10.37 * (1.0 + tp), 10.37 * 1.15, places=12)
        self.assertAlmostEqual(10.37 * (1.0 + sl), 10.37 * 0.92, places=12)

    def test_long_term_strategy_uses_exit_rules(self):
        strategy = object.__new__(LongTermStrategy)
        strategy.min_months = 3
        strategy.max_months = 6
        advice = strategy.get_hold_advice('600000')
        self.assertEqual(advice, {
            'code': '600000',
            'suggested_hold_months': '3-6个月',
            'advice': '建议按月跟踪北向资金变化和季报业绩',
        })
        self.assertEqual(exit_rules.hold_advice(strategy.min_months, strategy.max_months),
                         (advice['suggested_hold_months'], advice['advice']))

    def test_short_term_text_unchanged(self):
        # 关键不变式：短线文案完全不经过 exit_rules
        model = object.__new__(ScoringModel)
        model.sell_config = {'take_profit': 0.02, 'stop_loss': -0.02,
                             'time_stop_days': 3, 'stop_mode': 'fixed'}
        short = model._generate_reasoning({'price': 10.0}, {}, 'short')
        self.assertIn('T+3 时间止损', short)
        self.assertIn('+2%止盈', short)
        model.sell_config['take_profit'] = 0.03
        self.assertIn('+3%止盈', model._generate_reasoning({'price': 10.0}, {}, 'short'))
        # 短线不设止盈文案由 sell_config.take_profit<=0 触发，与长线 exit_rules 无关


if __name__ == '__main__':
    unittest.main(verbosity=2)
