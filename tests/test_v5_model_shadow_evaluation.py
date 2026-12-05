import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from core.intraday_oos_panel_v5 import build_t1_quote_panel
from core.model_challengers_v5 import challenger_artifact_hash
from core.model_shadow_evaluation_v5 import (
    join_model_shadow_scores, summarize_model_shadow,
)
from core.model_shadow_v5 import record_model_shadow
from scripts.collect_intraday_quotes import store_snapshot


class ModelShadowEvaluationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.quotes = root / 'quotes.db'
        self.shadow = root / 'model-shadow.db'

    @staticmethod
    def calendar(day):
        return day.weekday() < 5

    def _frame(self, day, prices):
        compact = day.replace('-', '')
        rows = []
        for index, price in enumerate(prices, 1):
            rows.append({
                'code': f'{index:06d}', 'name': f'样本{index}',
                'quote_time': compact + '145000',
                'quote_received_at': day + 'T14:50:01', 'price': price,
                'pre_close': 10, 'open': 10, 'high': max(price, 10) + 0.1,
                'low': min(price, 10) - 0.1, 'pct_chg': (price / 10 - 1) * 100,
                'volume': 100, 'amount': 100000, 'turnover': 1,
                'volume_ratio': 1, 'bid1_price': price - 0.01,
                'bid1_qty_raw': 10, 'ask1_price': price + 0.01,
                'ask1_qty_raw': 10,
            })
        frame = pd.DataFrame(rows)
        frame.attrs['expected_codes'] = len(frame)
        return frame

    def _store(self, day, prices, run_id):
        frame = self._frame(day, prices)
        received = datetime.fromisoformat(day + 'T14:50:02')
        store_snapshot(
            self.quotes, frame, received,
            universe_snapshot={
                'codes': frame['code'].tolist(), 'snapshot_id': 'u-' + day,
                'observed_at': datetime.fromisoformat(day + 'T14:30:00'),
                'source': 'test',
            },
            scheduler_run_id=run_id, decision_eligible=True,
            require_row_receipts=True)
        return received

    @staticmethod
    def _artifact():
        artifact = {
            'version': 1, 'model_id': 'elastic_net_return_proxy_v1',
            'model_family': 'ElasticNet',
            'training_data_convention': 'daily_close_proxy',
            'release_eligible': False, 'features': ['hot_theme', 'liq_dev'],
            'train_end_exclusive': '2026-06-30T00:00:00',
            'train_rows': 100, 'train_days': 20,
            'imputer_median': [50.0, 50.0],
            'scaler_mean': [50.0, 50.0], 'scaler_scale': [10.0, 10.0],
            'coefficients': [0.01, -0.01], 'intercept': 0.0,
            'alpha': 0.001, 'l1_ratio': 0.5, 'warning': 'shadow only',
            'metadata': {'forward_activation_not_before': '2026-12-07T14:50:00'},
        }
        artifact['artifact_hash'] = challenger_artifact_hash(artifact)
        return artifact

    @staticmethod
    def _model_rows():
        return [
            {'code': '000001', 'score': 72,
             'factor_scores': {'hot_theme': 80, 'liq_dev': 20,
                               'reversal_20d': 55, 'volatility': 70}},
            {'code': '000002', 'score': 68,
             'factor_scores': {'hot_theme': 60, 'liq_dev': 40,
                               'reversal_20d': 75, 'volatility': 65}},
            {'code': '000003', 'score': 60,
             'factor_scores': {'hot_theme': 20, 'liq_dev': 90,
                               'reversal_20d': 40, 'volatility': 55}},
        ]

    def _joined(self, with_exit=True):
        received = self._store('2026-12-07', [10.2, 9.8, 10.0], 'run-entry')
        record_model_shadow(
            self.shadow, self._model_rows(), received,
            scheduler_run_id='run-entry', challenger_artifact=self._artifact())
        if with_exit:
            self._store('2026-12-08', [10.4, 9.7, 10.1], 'run-exit')
        panel = build_t1_quote_panel(
            self.quotes, date(2026, 12, 7), date(2026, 12, 7),
            is_trading_day=self.calendar)
        return join_model_shadow_scores(self.shadow, panel)

    def test_replayed_rankings_join_and_mature_without_claiming_fills(self):
        joined = self._joined()
        self.assertEqual(len(joined), 15)
        self.assertEqual(set(joined['model_id']), {
            'g_frozen_v1', 'g_no_hot_theme_v1', 'g_no_liq_dev_v1',
            'g_reduced_core_v1', 'elastic_net_return_proxy_v1',
        })
        summary = summarize_model_shadow(joined, top_n=2, samples=100)
        self.assertEqual({row['mature_cohorts'] for row in summary['models']}, {1})
        self.assertTrue(all(not row['execution_verified'] for row in summary['models']))
        self.assertTrue(all(not row['passed_minimum_days']
                            for row in summary['comparisons_vs_g']))
        self.assertFalse(summary['costs_applied'])
        self.assertTrue(summary['cost_sensitivity_applied'])
        self.assertEqual(len(summary['cost_sensitivity_spec_hash']), 64)
        self.assertEqual(len(summary['cost_comparisons_vs_g']), 12)
        self.assertTrue(all(not row['passed_minimum_days']
                            for row in summary['cost_comparisons_vs_g']))
        for row in summary['models']:
            scenarios = row['cost_sensitivity']
            self.assertEqual([item['adverse_slippage_bps_per_side'] for item in scenarios],
                             [0, 5, 10])
            net = [item['mean_return'] for item in scenarios]
            self.assertTrue(all(value < row['mean_gross_quote_return'] for value in net))
            self.assertGreater(net[0], net[1])
            self.assertGreater(net[1], net[2])

    def test_missing_t1_snapshot_is_immature_not_zero(self):
        summary = summarize_model_shadow(self._joined(with_exit=False), top_n=2)
        self.assertEqual({row['mature_cohorts'] for row in summary['models']}, {0})
        self.assertTrue(all(row['mean_gross_quote_return'] is None
                            for row in summary['models']))
        self.assertTrue(all(all(item['mean_return'] is None
                                for item in row['cost_sensitivity'])
                            for row in summary['models']))

    def test_tampered_challenger_score_is_rejected(self):
        self._joined()
        with closing(sqlite3.connect(self.shadow)) as conn, conn:
            conn.execute("UPDATE model_shadow_features_v5 "
                         "SET challenger_scores_json='{}' WHERE code='000001'")
        panel = build_t1_quote_panel(
            self.quotes, '2026-12-07', '2026-12-07',
            is_trading_day=self.calendar)
        with self.assertRaisesRegex(ValueError, '重放'):
            join_model_shadow_scores(self.shadow, panel)

    def test_tampered_quote_return_is_rejected_before_cost_analysis(self):
        received = self._store('2026-12-07', [10.2, 9.8, 10.0], 'run-entry')
        record_model_shadow(
            self.shadow, self._model_rows(), received,
            scheduler_run_id='run-entry', challenger_artifact=self._artifact())
        self._store('2026-12-08', [10.4, 9.7, 10.1], 'run-exit')
        panel = build_t1_quote_panel(
            self.quotes, date(2026, 12, 7), date(2026, 12, 7),
            is_trading_day=self.calendar)
        panel.loc[0, 'gross_quote_return'] = 99
        with self.assertRaisesRegex(ValueError, '收益与买一卖一'):
            join_model_shadow_scores(self.shadow, panel)

    def test_cost_adjusted_paired_comparison_uses_same_frozen_scenario(self):
        rows = []
        for offset in range(25):
            signal = pd.Timestamp('2026-01-05') + pd.Timedelta(days=offset)
            for model_id, model_hash, exit_price in (
                    ('g_frozen_v1', 'a' * 64, 10.10),
                    ('candidate', 'b' * 64, 10.20)):
                rows.append({
                    'model_id': model_id, 'model_spec_hash': model_hash,
                    'signal_time': signal, 'rank': 1, 'cohort_present': True,
                    'label_available_at': signal + pd.Timedelta(days=1),
                    'entry_ask1_price': 10.0, 'exit_bid1_price': exit_price,
                    'gross_quote_return': exit_price / 10.0 - 1,
                })
        summary = summarize_model_shadow(pd.DataFrame(rows), top_n=1,
                                         samples=200, seed=7)
        self.assertEqual(len(summary['cost_comparisons_vs_g']), 3)
        self.assertTrue(all(row['passed_minimum_days']
                            for row in summary['cost_comparisons_vs_g']))
        self.assertTrue(all(row['beats_g_at_95pct']
                            for row in summary['cost_comparisons_vs_g']))


if __name__ == '__main__':
    unittest.main()
