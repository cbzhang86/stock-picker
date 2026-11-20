import unittest
from core.backtest_engine import BacktestResult
from reports.backtest_report import generate_backtest_report, generate_daily_report


class ReportSemanticsTests(unittest.TestCase):
    def test_proxy_results_do_not_generate_weight_change_advice(self):
        result = BacktestResult('fixture', ('2026-01-01', '2026-02-01'), 20, 1,
                                80, 1, 0, 1, -1, -1, 1, 0, 0, 0, [])
        report = generate_backtest_report(result)
        self.assertIn('不可执行的历史代理口径', report)
        self.assertNotIn('胜率良好', report)
        self.assertNotIn('通过权重优化提升', report)

    def test_short_recommendation_states_next_session_exit_goal(self):
        report = generate_daily_report([{'code': '600000', 'price': 10}], 'short')
        self.assertIn('目标下一交易日按纪律卖出', report)
        self.assertNotIn('T+3时间止损', report)

    def test_short_description_separates_goal_from_legacy_simulation(self):
        from strategies.short_term import ShortTermStrategy
        from types import SimpleNamespace
        strategy = ShortTermStrategy.__new__(ShortTermStrategy)
        strategy.config = {'sell': {'take_profit': .03, 'stop_loss': -.01, 'time_stop_days': 3}}
        strategy.scoring_model = SimpleNamespace(get_weights=lambda mode: {'example': 1})
        description = strategy.describe()
        self.assertIn('14:57 前', description)
        self.assertIn('目标下一交易日卖出', description)
        self.assertIn('不是已验证的次日退出方案', description)
        self.assertIn('T+3 时间止损', description)
        self.assertIn('止盈 3%', description)

    def test_legacy_oos_report_does_not_claim_live_evidence(self):
        from core.oos_validator import OOSValidator
        report = OOSValidator.report(None, {'meta': {}, 'split': {}, 'factors': {}})
        self.assertIn('旧版研究诊断，非生产验收', report)
        self.assertIn('可能包含事后回填', report)
        self.assertIn('不可作为模型优越性', report)
