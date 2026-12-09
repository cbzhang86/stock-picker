# -*- coding: utf-8 -*-
"""决策一页纸与告警分级最小单测（unittest；无需 pytest）。

覆盖：run_context 缺失、脏数值(NaN/None/Inf)、市场宽度闸门关闭、
ensemble 退化、告警分级与排序。只读写临时目录，不触碰 data/reports。
"""
import json
import math
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core.trading_calendar import beijing_now
from reports.decision_onepager import build_decision_onepager, load_run_context
from reports.alerts import evaluate_alerts

DAY = beijing_now().strftime('%Y%m%d')
TODAY = beijing_now().date().isoformat()


def sample_ctx(**overrides):
    """构造符合 run_context schema 的最小样本。"""
    ctx = {
        'run_id': DAY,
        'date': TODAY,
        'mode': 'short',
        'publication_status': 'candidate_only',
        'market': {'total': 1234.0, 'level': '中性'},
        'thresholds': {'effective_min_score': 70.0, 'effective_top_n': 5, 'config_min_score': 68.0},
        'regime': {
            'skip': False,
            'position_scale': 0.8,
            'vol_breaker': {'triggered': False, 'median_abs_pct': 1.2},
            'losing_streak': {'triggered': False, 'scale': 1.0},
            'killswitch': {'triggered': False, 'cum_return': 0.0, 'n_days': 0},
            'momentum_filter': {'before': 10, 'after': 8, 'removed': 2},
            'crowding': {'breaker': False, 'reason': '', 'scale': 1.0},
            'market_gate': {'open': True, 'breadth': 0.55, 'top_n': 5, 'reason': ''},
        },
        'ensemble': {
            'policy_enabled': True,
            'conflict_action': 'keep',
            'dropped': [],
        },
        'recommended': [{'code': '000001', 'score': 88.0}],
        'data_source_status': {},
        'stop_reason': '',
    }
    ctx.update(overrides)
    return ctx


class OnepagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, ctx, day=DAY):
        with open(os.path.join(self.dir, f'run_context_{day}.json'), 'w', encoding='utf-8') as f:
            json.dump(ctx, f, ensure_ascii=False)

    def test_missing_run_context(self):
        text, payload = build_decision_onepager(date_str=DAY, reports_dir=self.dir)
        self.assertIn('决策一页纸', text)
        self.assertIn('run_context 缺失', text)
        self.assertFalse(payload['available'])
        self.assertIsNotNone(payload['note'])
        self.assertIsNone(load_run_context(DAY, self.dir))

    def test_dirty_numbers_never_render_nan_or_inf(self):
        ctx = sample_ctx()
        ctx['market']['total'] = float('nan')
        ctx['thresholds']['effective_min_score'] = None
        ctx['thresholds']['effective_top_n'] = float('inf')
        ctx['regime']['position_scale'] = float('nan')
        ctx['recommended'] = [{'code': '000001', 'score': float('nan')},
                              {'code': '000002', 'score': None}]
        self._write(ctx)
        text, payload = build_decision_onepager(date_str=DAY, reports_dir=self.dir)
        low = text.lower()
        self.assertNotIn('nan', low)
        self.assertNotIn('inf', low)
        self.assertIn('未知', text)
        self.assertIsNone(payload['market']['total'])
        self.assertIsNone(payload['thresholds']['effective_min_score'])
        self.assertIsNone(payload['thresholds']['effective_top_n'])
        self.assertIsNone(payload['recommendations']['top_score'])

    def test_market_gate_closed(self):
        ctx = sample_ctx()
        ctx['regime']['market_gate'] = {'open': False, 'breadth': 0.30,
                                        'top_n': 0, 'reason': '宽度不足'}
        self._write(ctx)
        text, payload = build_decision_onepager(date_str=DAY, reports_dir=self.dir)
        self.assertIn('闸门 否', text)
        self.assertIs(payload['market_gate']['open'], False)
        alerts = evaluate_alerts(ctx, None)
        self.assertTrue(any(a['code'] == 'MARKET_GATE_CLOSED' for a in alerts))

    def test_ensemble_degraded(self):
        ctx = sample_ctx()
        ctx['ensemble'] = {
            'policy_enabled': False,
            'conflict_action': 'drop',
            'dropped': [{'code': '300001', 'score': 70.0, 'delta': -3.0}],
        }
        self._write(ctx)
        text, payload = build_decision_onepager(date_str=DAY, reports_dir=self.dir)
        self.assertIn('集成策略 未启用', text)
        self.assertIn('300001', text)
        self.assertEqual(payload['ensemble']['dropped_count'], 1)
        codes = {a['code'] for a in evaluate_alerts(ctx, None)}
        self.assertIn('ENSEMBLE_DROPPED', codes)
        self.assertIn('ENSEMBLE_CONFLICT_DROP', codes)
        self.assertIn('ENSEMBLE_DISABLED', codes)

    def test_alert_grading_and_order(self):
        ctx = sample_ctx()
        ctx['regime']['killswitch'] = {'triggered': True, 'cum_return': -8.0, 'n_days': 3}
        ctx['stop_reason'] = '数据不足'
        source = {'akshare_codes': {'available': False, 'label': '代码表', 'last_error': 'boom'}}
        alerts = evaluate_alerts(ctx, source)
        self.assertTrue(alerts)
        levels = [a['level'] for a in alerts]
        self.assertEqual(levels, sorted(levels, key=lambda x: {'CRIT': 0, 'WARN': 1, 'INFO': 2}[x]))
        self.assertTrue(any(a['code'] == 'DATA_SOURCE_CRITICAL' and a['level'] == 'CRIT' for a in alerts))
        self.assertTrue(any(a['code'] == 'KILLSWITCH_TRIGGERED' and a['level'] == 'WARN' for a in alerts))
        self.assertTrue(any(a['code'] == 'STOP_REASON' and a['level'] == 'WARN' for a in alerts))
        self.assertTrue(all(set(a) >= {'level', 'code', 'message'} for a in alerts))

    def test_stale_context_is_critical(self):
        ctx = sample_ctx(date='2020-01-01', run_id='20200101')
        alerts = evaluate_alerts(ctx, None)
        self.assertTrue(any(a['code'] == 'RUN_CONTEXT_STALE' and a['level'] == 'CRIT' for a in alerts))

    def test_missing_context_alert(self):
        alerts = evaluate_alerts(None, None)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]['level'], 'CRIT')
        self.assertEqual(alerts[0]['code'], 'RUN_CONTEXT_MISSING')


if __name__ == '__main__':
    unittest.main(verbosity=2)
