import tempfile
import unittest
import json
from pathlib import Path

import numpy as np
import pandas as pd

from core.model_challengers_v5 import (
    FROZEN_G_WEIGHTS_V1,
    challenger_artifact_hash,
    evaluate_challengers,
    fit_elastic_net_artifact,
    fit_challengers,
    frozen_g_spec_hash,
    load_challenger_artifact,
    score_elastic_net_artifact,
)
from scripts.research_v5_model_challengers import (
    _load_production_g,
    _training_available_features,
)


def _panel(days=52, stocks=6):
    dates = pd.bdate_range('2026-01-02', periods=days + 1)
    rows = []
    for day_index, day in enumerate(dates[:-1]):
        for stock_index in range(stocks):
            reversal = (stock_index * 17 + day_index * 3) % 100
            hot = 80 if stock_index == day_index % stocks else 40
            liq = (stock_index * 11 + day_index * 5) % 100
            noise = ((stock_index + day_index) % 3 - 1) * 0.001
            net = (reversal - 50) / 5000 + (liq - 50) / 10000 + noise
            rows.append({
                'code': f'{stock_index + 1:06d}',
                'signal_time': day + pd.Timedelta(hours=14, minutes=50),
                'feature_available_at': day + pd.Timedelta(hours=14, minutes=49),
                'label_end': dates[day_index + 1] + pd.Timedelta(hours=14, minutes=50),
                'label_available_at': dates[day_index + 1] + pd.Timedelta(hours=14, minutes=50),
                'net_return': net,
                'hot_theme': hot,
                'liq_dev': liq,
                'reversal_20d': reversal,
                'volatility': 100 - reversal,
            })
    return pd.DataFrame(rows)


class ChallengerModelTests(unittest.TestCase):
    FEATURES = ['hot_theme', 'liq_dev', 'reversal_20d', 'volatility']

    def test_fixed_models_produce_aligned_oos_comparison(self):
        panel = _panel()
        result = fit_challengers(
            panel, self.FEATURES, '2026-02-10', '2026-02-12', '2026-03-20',
            include_lightgbm=False)
        self.assertIn('g_frozen_v1', result['predictions'])
        self.assertIn('hist_gbdt_return_v1', result['predictions'])
        self.assertEqual(result['g_spec_hash'], frozen_g_spec_hash())
        evaluated = evaluate_challengers(result, top_n=2, samples=100)
        self.assertGreaterEqual(evaluated['comparable_days'], 20)
        self.assertIn('elastic_net_return_v1', evaluated['comparisons_vs_g'])
        self.assertEqual(evaluated['metrics']['g_frozen_v1']['trades'],
                         evaluated['comparable_days'] * 2)

    def test_g_ablation_really_changes_the_score(self):
        panel = _panel()
        result = fit_challengers(
            panel, self.FEATURES, '2026-02-10', '2026-02-12', '2026-03-20',
            include_lightgbm=False)
        predictions = result['predictions']
        self.assertFalse(np.allclose(predictions['g_frozen_v1'],
                                     predictions['g_no_hot_theme_v1']))

    def test_future_feature_is_rejected(self):
        panel = _panel()
        panel.loc[0, 'feature_available_at'] = panel.loc[0, 'signal_time'] + pd.Timedelta(seconds=1)
        with self.assertRaisesRegex(ValueError, '晚于信号'):
            fit_challengers(panel, self.FEATURES, '2026-02-10', '2026-02-12',
                            '2026-03-20', include_lightgbm=False)

    def test_incomplete_returns_cannot_be_evaluated(self):
        panel = _panel()
        result = fit_challengers(
            panel, self.FEATURES, '2026-02-10', '2026-02-12', '2026-03-20',
            include_lightgbm=False)
        result['predictions'].loc[result['predictions'].index[0], 'net_return'] = np.nan
        with self.assertRaisesRegex(ValueError, '完整净收益'):
            evaluate_challengers(result, top_n=2, samples=100)

    def test_production_g_drift_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'data' / 'weights').mkdir(parents=True)
            changed = dict(FROZEN_G_WEIGHTS_V1)
            changed['hot_theme'] = 0.54
            (root / 'data' / 'weights' / 'v1.json').write_text(
                __import__('json').dumps({'short': changed}), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, '漂移'):
                _load_production_g(root)

    def test_feature_available_only_in_test_is_not_used_for_training(self):
        panel = _panel()
        panel['future_only_feature'] = np.nan
        cutoff = pd.Timestamp('2026-02-10')
        panel.loc[pd.to_datetime(panel['signal_time']) >= cutoff,
                  'future_only_feature'] = 1.0
        usable, excluded = _training_available_features(
            panel, [*self.FEATURES, 'future_only_feature'], cutoff)
        self.assertNotIn('future_only_feature', usable)
        self.assertIn('future_only_feature', excluded)

    def test_frozen_elastic_net_artifact_replays_and_detects_tamper(self):
        panel = _panel()
        artifact = fit_elastic_net_artifact(
            panel, self.FEATURES, '2026-02-10',
            metadata={'forward_activation_not_before': '2026-12-07T14:50:00'})
        scores = score_elastic_net_artifact(panel.loc[:7, self.FEATURES], artifact)
        self.assertEqual(len(scores), 8)
        self.assertTrue(np.isfinite(scores).all())
        self.assertEqual(artifact['artifact_hash'], challenger_artifact_hash(artifact))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'artifact.json'
            path.write_text(json.dumps(artifact), encoding='utf-8')
            self.assertEqual(load_challenger_artifact(path), artifact)
            tampered = dict(artifact)
            tampered['intercept'] += 0.01
            path.write_text(json.dumps(tampered), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, '摘要'):
                load_challenger_artifact(path)

    def test_frozen_artifact_excludes_incomplete_training_day(self):
        panel = _panel()
        baseline = fit_elastic_net_artifact(panel, self.FEATURES, '2026-02-10')
        affected_day = pd.Timestamp('2026-01-09')
        mask = pd.to_datetime(panel['signal_time']).dt.normalize().eq(affected_day)
        panel.loc[mask.idxmax(), 'label_available_at'] = pd.NaT
        artifact = fit_elastic_net_artifact(panel, self.FEATURES, '2026-02-10')
        self.assertEqual(artifact['train_rows'], baseline['train_rows'] - mask.sum())


if __name__ == '__main__':
    unittest.main()
