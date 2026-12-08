# -*- coding: utf-8 -*-
"""portfolio/exit_plan.py 单测（2026-12-05）—— 5.5.3 / 5.5.4 执行卡的回归锁定。

这个文件的重点是**守住"旧口径不回流"**：
  · config.yml 现在还是 take_profit 0.02 / stop_loss -0.02 / time_stop_days 3，
    而 5.5.3 已经证明 ±2% 是负贡献。from_config 必须把旧值吃掉并告警，
    绝不能让调用方拿到 -2%——这条一旦破，简报会重新渲染出错误的执行纪律。
  · describe() 是替代 reports/market_briefing.py:481 写死文本的渲染源，
    因此断言"不含 +2% / -2%"是在守渲染层，而不是在守实现细节。
"""
import logging
import os
import sys
import unittest

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from portfolio import exit_plan  # noqa: E402
from portfolio.exit_plan import (  # noqa: E402
    CATASTROPHE_STOP,
    HOLD_DAYS,
    STOP_LOSS,
    TAKE_PROFIT,
    describe,
    from_config,
    plan,
)

# config.yml:157-160 的现状（旧口径），逐键照抄，作为"最坏情况"输入
LEGACY_SELL = {
    'take_profit': 0.02,
    'stop_loss': -0.02,
    'time_stop_days': 3,
    'stop_mode': 'fixed',
    'atr_mult': 1.0,
    'standardize': False,
}


class ExitPlanTestCase(unittest.TestCase):
    """统一在 setUp 里清掉 warning 去重缓存，避免用例之间互相影响。"""

    def setUp(self):
        exit_plan._reset_warn_cache()

    # ── 1. 默认执行卡 ──────────────────────────────────────
    def test_module_constants(self):
        """常量就是 5.5 的定稿：持 4 日 / 只留 -9% / 不设止盈 / 不设常规止损。"""
        self.assertEqual(HOLD_DAYS, 4)
        self.assertEqual(CATASTROPHE_STOP, -0.09)
        self.assertIsNone(TAKE_PROFIT)
        self.assertIsNone(STOP_LOSS)

    def test_default_plan_values(self):
        """默认执行卡的每个字段值都正确，且不设止盈/止损是 None（不是 0、不是缺键）。"""
        card = plan()
        self.assertEqual(card['hold_days'], 4)
        self.assertEqual(card['exit_mode'], 'close_on_day_n')
        self.assertEqual(card['catastrophe_stop'], -0.09)
        self.assertIn('take_profit', card)
        self.assertIn('stop_loss', card)
        self.assertIsNone(card['take_profit'])
        self.assertIsNone(card['stop_loss'])
        self.assertIsInstance(card['exit_date_hint'], str)
        self.assertTrue(card['exit_date_hint'].startswith('T+4 收盘卖出'))
        self.assertIn('灾难止损', card['rationale'])
        self.assertIsNone(card['catastrophe_stop_price'])  # 未给买入价

    def test_plan_catastrophe_stop_price(self):
        """plan(entry_price=10) → 灾难止损触发价 9.1（10 × 0.91），保留 4 位小数。"""
        card = plan(entry_price=10)
        self.assertEqual(card['catastrophe_stop_price'], 9.1)

    def test_plan_catastrophe_stop_price_other_prices(self):
        """其它买入价同样按 -9% 折算。"""
        self.assertEqual(plan(entry_price=20)['catastrophe_stop_price'], 18.2)
        self.assertEqual(plan(entry_price=7.5)['catastrophe_stop_price'], 6.825)

    def test_plan_invalid_entry_price(self):
        """非法买入价（None / 0 / 负数 / NaN / 字符串）不抛异常，触发价为 None。"""
        for bad in (None, 0, -3.2, float('nan'), '10'):
            with self.subTest(bad=bad):
                card = plan(entry_price=bad)
                self.assertIsNone(card['catastrophe_stop_price'])
                self.assertEqual(card['hold_days'], 4)

    def test_plan_ignores_legacy_take_profit_and_stop_loss(self):
        """plan() 收到 take_profit / stop_loss 时不采纳，并 warning —— ±2% 没有后门。"""
        with self.assertLogs('portfolio.exit_plan', level='WARNING') as cm:
            card = plan(entry_price=10, take_profit=0.02, stop_loss=-0.02)
        self.assertIsNone(card['take_profit'])
        self.assertIsNone(card['stop_loss'])
        self.assertEqual(card['catastrophe_stop'], -0.09)
        joined = '\n'.join(cm.output)
        self.assertIn('已忽略', joined)
        self.assertIn('take_profit=0.02', joined)

    def test_plan_entry_date_hint_skips_weekend(self):
        """买入日 2026-12-04（周五）→ T+4 自然日估算落在 2026-12-10（周四，跳过周末）。"""
        card = plan(entry_price=10, entry_date='2026-12-04')
        self.assertIn('2026-12-10', card['exit_date_hint'])
        self.assertIn('周四', card['exit_date_hint'])

    # ── 2. from_config：旧口径兼容层 ───────────────────────
    def test_from_config_legacy_returns_new_params_and_warns(self):
        """旧口径配置（±2% / T+3）→ 返回新口径，且产生 warning。"""
        cfg = {'short_term': {'sell': dict(LEGACY_SELL)}}
        with self.assertLogs('portfolio.exit_plan', level='WARNING') as cm:
            out = from_config(cfg)

        self.assertEqual(out['hold_days'], 4)
        self.assertEqual(out['catastrophe_stop'], -0.09)
        self.assertEqual(out['exit_mode'], 'close_on_day_n')
        self.assertIsNone(out['take_profit'], "旧口径的 +2% 止盈不得回流")
        self.assertIsNone(out['stop_loss'], "旧口径的 -2% 止损不得回流")
        self.assertTrue(out['legacy_config_detected'])

        joined = '\n'.join(cm.output)
        self.assertIn('WARNING', joined)
        self.assertIn('旧口径', joined)
        self.assertIn('已按 5.5 覆盖', joined)
        # warnings 字段本身也要能被调用方读取（不只写进日志）
        self.assertTrue(out['warnings'])
        self.assertIn('已按 5.5 覆盖', out['warnings'][0])

    def test_from_config_never_returns_legacy_numbers(self):
        """无论配置怎么写，返回值里都不允许出现 -0.02 / 0.02 / 3 这三个旧数。"""
        cases = [
            {'short_term': {'sell': dict(LEGACY_SELL)}},   # 完整 config
            {'sell': dict(LEGACY_SELL)},                   # short_term 段
            dict(LEGACY_SELL),                             # 直接传 sell 段
        ]
        for cfg in cases:
            with self.subTest(cfg=list(cfg.keys())):
                out = from_config(cfg)
                self.assertIsNone(out['take_profit'])
                self.assertIsNone(out['stop_loss'])
                self.assertEqual(out['hold_days'], 4)
                self.assertEqual(out['catastrophe_stop'], -0.09)

    def test_from_config_warning_is_deduplicated(self):
        """同一份冲突配置只 warning 一次（长驻进程每交易日渲染，不刷屏）。"""
        cfg = {'short_term': {'sell': dict(LEGACY_SELL)}}
        with self.assertLogs('portfolio.exit_plan', level='WARNING') as cm:
            from_config(cfg)
            from_config(cfg)
            from_config(cfg)
        self.assertEqual(len(cm.output), 1)
        # 但 warnings 字段每次都要给出（调用方可能只看返回值）
        self.assertTrue(from_config(cfg)['warnings'])

    def test_from_config_empty_or_missing(self):
        """None / 空 dict / 结构不符 / sell 为空 → 5.5 定值，且不告警。"""
        for cfg in (None, {}, {'sell': {}}, {'unrelated': 1}, {'sell': 'oops'}):
            with self.subTest(cfg=cfg):
                with self.assertNoLogs('portfolio.exit_plan', level='WARNING'):
                    out = from_config(cfg)
                self.assertEqual(out['hold_days'], 4)
                self.assertEqual(out['catastrophe_stop'], -0.09)
                self.assertIsNone(out['take_profit'])
                self.assertIsNone(out['stop_loss'])
                self.assertFalse(out['legacy_config_detected'])
                self.assertEqual(out['warnings'], [])

    def test_from_config_accepts_new_keys(self):
        """新口径键（hold_days / catastrophe_stop）合法时生效，不告警。"""
        cfg = {'short_term': {'sell': {'hold_days': 4, 'catastrophe_stop': -0.09,
                                       'exit_mode': 'close_on_day_n'}}}
        with self.assertNoLogs('portfolio.exit_plan', level='WARNING'):
            out = from_config(cfg)
        self.assertEqual(out['hold_days'], 4)
        self.assertEqual(out['catastrophe_stop'], -0.09)
        self.assertFalse(out['legacy_config_detected'])

    def test_from_config_warns_on_deviation(self):
        """故意改成 3 日 / -6% 时，采纳但必须 warning（可以调，不许静默漂移）。"""
        cfg = {'sell': {'hold_days': 3, 'catastrophe_stop': -0.06}}
        with self.assertLogs('portfolio.exit_plan', level='WARNING') as cm:
            out = from_config(cfg)
        self.assertEqual(out['hold_days'], 3)
        self.assertEqual(out['catastrophe_stop'], -0.06)
        self.assertEqual(len(out['warnings']), 2)
        joined = '\n'.join(cm.output)
        self.assertIn('偏离 5.5 定值', joined)

    def test_from_config_invalid_catastrophe_stop_falls_back(self):
        """非法灾难止损（正数 / 过浅）回落到 -0.09 并告警。"""
        for bad in (0.09, -0.01, 'x', float('nan')):
            with self.subTest(bad=bad):
                exit_plan._reset_warn_cache()
                out = from_config({'sell': {'catastrophe_stop': bad}})
                self.assertEqual(out['catastrophe_stop'], -0.09)

    def test_from_config_unsupported_exit_mode(self):
        """未实现的 exit_mode 不采纳，保持 close_on_day_n 并告警。"""
        out = from_config({'sell': {'exit_mode': 'intraday'}})
        self.assertEqual(out['exit_mode'], 'close_on_day_n')
        self.assertTrue(any('exit_mode' in w for w in out['warnings']))

    def test_from_config_matches_plan_shape(self):
        """from_config 与 plan() 同构（同一组键），便于直接互换。"""
        self.assertEqual(set(from_config({}).keys()) - {'source', 'legacy_config_detected',
                                                        'warnings'},
                         set(plan().keys()))

    def test_from_config_real_config_yml(self):
        """真实 config.yml（当前仍是旧口径）**只读**校验：必须返回新口径 + 告警。

        config.yml 未来被改成新口径时，本用例只要求"不回流旧数"，不强制 legacy 标志。
        """
        path = os.path.join(ROOT, 'config.yml')
        if not os.path.exists(path):
            self.skipTest('config.yml 不存在')
        with open(path, encoding='utf-8') as f:
            cfg = yaml.safe_load(f) or {}
        out = from_config(cfg)
        self.assertIsNone(out['take_profit'])
        self.assertIsNone(out['stop_loss'])
        self.assertEqual(out['hold_days'], 4)
        self.assertEqual(out['catastrophe_stop'], -0.09)
        sell = (cfg.get('short_term') or {}).get('sell') or {}
        if sell.get('take_profit') or sell.get('stop_loss') or sell.get('time_stop_days'):
            self.assertTrue(out['legacy_config_detected'], 'config.yml 仍是旧口径却没识别出来')
            self.assertTrue(out['warnings'], '旧口径配置必须产生 warning')

    # ── 3. describe()：渲染层不再出现 ±2% ──────────────────
    def test_describe_replaces_legacy_footnote(self):
        """describe() 不含 +2% / -2%，且含 '4' 与 '9%'（hold_days 与灾难止损）。"""
        text = describe()
        for banned in ('+2%', '-2%', '－2%', '＋2%'):
            self.assertNotIn(banned, text, f'render 文本仍残留旧口径 {banned}')
        self.assertIn('4', text)
        self.assertIn('9%', text)
        self.assertIn('灾难止损', text)

    def test_describe_lines_consistent(self):
        """describe_lines() 与 describe() 内容一致，便于简报逐行追加。"""
        text = describe()
        lines = exit_plan.describe_lines()
        self.assertEqual('\n'.join(lines), text)
        self.assertGreaterEqual(len(lines), 2)


if __name__ == '__main__':
    unittest.main()
