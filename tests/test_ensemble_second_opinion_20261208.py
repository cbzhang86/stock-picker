# -*- coding: utf-8 -*-
"""2026-12-08 用户 m26890 方案1：专家 ensemble 第二意见真正起作用的回归测试。

覆盖：①配置门控默认 drop / 可关闭；②drop/shadow/warn 三态；③回测跳过门控保留分桶样本；
     ④predictions 增量迁移五列 + 缺失写 NULL（不伪造 0）；⑤backtest 按 confidence 分桶统计。
"""
import os
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from strategies.short_term import ShortTermStrategy
from feedback.tracker import PredictionTracker
from core.backtest_engine import BacktestEngine
from scripts.migrate_v5_prediction_provenance import migrate


def _rec(code, score=80.0, confidence=None, ens=None):
    r = {'code': code, 'name': code, 'score': score, 'rating': 'A',
         'price': 10.0, 'breakdown': {}, 'quote_cutoff': '20261208145000'}
    if confidence is not None:
        r['confidence'] = confidence
    if ens is not None:
        r['ensemble_score'] = ens
    return r


class TestEnsembleConflictPolicy(unittest.TestCase):

    def _strategy(self, **kw):
        cfg = {'buy': {'ensemble_policy': kw}}
        return ShortTermStrategy(cfg)

    def test_default_drop_from_config(self):
        s = self._strategy()
        self.assertTrue(s.ensemble_policy_enabled)
        self.assertEqual(s.ensemble_conflict_action, 'drop')

    def test_config_disables_gate(self):
        s = self._strategy(enabled=False)
        self.assertFalse(s.ensemble_policy_enabled)

    def test_explicit_warn_action(self):
        s = self._strategy(conflict_action='warn')
        self.assertEqual(s.ensemble_conflict_action, 'warn')

    def test_drop_removes_conflict_only(self):
        s = self._strategy(conflict_action='drop')
        recs = [_rec('600000', confidence='high'),
                _rec('000001', confidence='conflict'),
                _rec('600519', confidence='low_coverage')]
        out = s._apply_ensemble_conflict_policy(list(recs), False)
        self.assertEqual([r['code'] for r in out], ['600000', '600519'])
        self.assertEqual([r['code'] for r in s._ensemble_dropped], ['000001'])
        self.assertTrue(recs[1].get('ensemble_conflict'))

    def test_shadow_downgrades_instead_of_dropping(self):
        s = self._strategy(conflict_action='shadow')
        recs = [_rec('600000', confidence='conflict'), _rec('000001', confidence='high')]
        out = s._apply_ensemble_conflict_policy(list(recs), False)
        self.assertEqual(len(out), 2)
        self.assertTrue(out[0].get('shadow'))
        self.assertIn('ensemble', out[0].get('shadow_reason', ''))
        self.assertEqual(s._ensemble_dropped, [])

    def test_warn_keeps_all(self):
        s = self._strategy(conflict_action='warn')
        recs = [_rec('600000', confidence='conflict')]
        out = s._apply_ensemble_conflict_policy(list(recs), False)
        self.assertEqual(len(out), 1)
        self.assertNotIn('shadow', out[0])

    def test_disabled_keeps_all(self):
        s = self._strategy(enabled=False, conflict_action='drop')
        recs = [_rec('600000', confidence='conflict')]
        out = s._apply_ensemble_conflict_policy(list(recs), False)
        self.assertEqual(len(out), 1)

    def test_backtest_keeps_conflict_samples(self):
        s = self._strategy(conflict_action='drop')
        recs = [_rec('600000', confidence='conflict')]
        out = s._apply_ensemble_conflict_policy(list(recs), True)
        self.assertEqual(len(out), 1)
        self.assertEqual(s._ensemble_dropped, [])


class TestPredictionEnsembleColumns(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = os.path.join(self.tmp.name, 'predictions.db')

    def tearDown(self):
        self.tmp.cleanup()

    def test_migration_and_null_semantics(self):
        conn = sqlite3.connect(self.db)
        conn.execute('CREATE TABLE predictions (id INTEGER PRIMARY KEY, date TEXT, code TEXT, '
                     'name TEXT, mode TEXT, score REAL, rating TEXT, buy_price REAL, '
                     'model_version TEXT, factor_scores TEXT, created_at TEXT)')
        conn.commit()
        conn.close()
        t = PredictionTracker(self.db)
        migrate(self.db, os.path.join(self.tmp.name, 'before1.db'))
        conn = sqlite3.connect(self.db)
        cols = {r[1] for r in conn.execute('PRAGMA table_info(predictions)').fetchall()}
        for c in ('ensemble_score', 'expert_score', 'expert_delta', 'expert_coverage', 'confidence'):
            self.assertIn(c, cols)
        rec = _rec('600000', confidence='conflict', ens=75.48)
        rec['expert_score'] = 59.67
        rec['expert_delta'] = -28.0
        rec['expert_coverage'] = 0.55
        ok = t.log_short_batch('2026-12-08', [rec], report_text='r', briefing_text='b')
        self.assertTrue(ok)
        row = conn.execute('SELECT ensemble_score,expert_score,expert_delta,expert_coverage,confidence '
                           'FROM predictions WHERE code=?', ('600000',)).fetchone()
        self.assertAlmostEqual(row[0], 75.48, places=3)
        self.assertAlmostEqual(row[2], -28.0, places=3)
        self.assertEqual(row[4], 'conflict')
        p2 = os.path.join(self.tmp.name, 'p2.db')
        t2 = PredictionTracker(p2)
        migrate(p2, os.path.join(self.tmp.name, 'before2.db'))
        ok2 = t2.log_short_batch('2026-12-08', [_rec('000001')], report_text='r', briefing_text='b')
        self.assertTrue(ok2)
        conn2 = sqlite3.connect(p2)
        row2 = conn2.execute('SELECT ensemble_score,expert_score,expert_delta,expert_coverage,confidence '
                             'FROM predictions WHERE code=?', ('000001',)).fetchone()
        self.assertEqual(row2, (None, None, None, None, None))
        conn.close()
        conn2.close()


class TestBacktestEnsembleBuckets(unittest.TestCase):

    def test_buckets_and_missing(self):
        details = [
            {'confidence': 'high', 'return_t1': 0.02},
            {'confidence': 'high', 'return_t1': -0.01},
            {'confidence': 'conflict', 'return_t1': -0.03},
            {'confidence': None, 'return_t1': 0.01},
            {'confidence': 'high', 'return_t1': None},
        ]
        out = BacktestEngine._calc_ensemble_performance(details)
        self.assertEqual(out['high']['n'], 2)
        self.assertAlmostEqual(out['high']['avg_return_t1'], 0.005, places=4)
        self.assertEqual(out['high']['win_rate'], 50.0)
        self.assertEqual(out['conflict']['n'], 1)
        self.assertAlmostEqual(out['conflict']['avg_return_t1'], -0.03, places=4)
        self.assertEqual(out['missing']['n'], 1)


if __name__ == '__main__':
    unittest.main()
