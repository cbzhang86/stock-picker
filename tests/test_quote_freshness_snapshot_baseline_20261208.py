"""2026-12-08 时效熔断方案2：快照采集时刻作基准 + pipeline 硬护栏回归。"""
import unittest
from datetime import datetime

import pandas as pd

from core.data_quality_monitor import DataQualityMonitor


class SnapshotBaselineTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 8, 14, 51)
        self.quotes = pd.DataFrame({
            'code': ['000001', '000002', '000003'],
            'quote_time': ['20261208144600', '20261208144620', '20261208144641'],
            'quote_received_at': ['2026-12-08T14:46:50'] * 3,
        })
        self.quotes.attrs['expected_codes'] = 3

    def test_default_wall_clock_still_expires(self):
        fresh, reason = DataQualityMonitor.fresh_quotes(self.quotes, self.now)
        self.assertTrue(fresh.empty)
        self.assertIn('覆盖不足', reason)

    def test_as_of_baseline_accepts_snapshot_despite_long_pipeline(self):
        fresh, reason = DataQualityMonitor.fresh_quotes(
            self.quotes, self.now, as_of='2026-12-08T14:46:50', max_pipeline_seconds=360)
        self.assertEqual(len(fresh), 3)
        self.assertIsNone(reason)

    def test_pipeline_guard_rejects_stale_snapshot(self):
        fresh, reason = DataQualityMonitor.fresh_quotes(
            self.quotes, self.now, as_of='2026-12-08T14:46:50', max_pipeline_seconds=120)
        self.assertTrue(fresh.empty)
        self.assertIn('护栏', reason)

    def test_bad_as_of_reasons(self):
        for as_of, expected in [
            ('2026-12-08T14:52:00', '晚于复检时刻'),
            ('not-a-time', '不可验证'),
        ]:
            fresh, reason = DataQualityMonitor.fresh_quotes(self.quotes, self.now, as_of=as_of)
            self.assertTrue(fresh.empty)
            self.assertIn(expected, reason)

    def test_recommendation_freshness_uses_embedded_snapshot_baseline(self):
        rec = [{'code': '000001', 'quote_cutoff': '20261208144600',
                'quote_as_of': '2026-12-08T14:46:50',
                'quote_pipeline_max_seconds': 360,
                'quote_source_time': '20261208144600',
                'quote_received_at': '2026-12-08T14:46:50'}]
        self.assertIsNone(DataQualityMonitor.recommendation_freshness_reason(
            rec, self.now, require_quote_evidence=True))
        bounded = [{**rec[0], 'quote_pipeline_max_seconds': 120}]
        self.assertIn('护栏', DataQualityMonitor.recommendation_freshness_reason(
            bounded, self.now, require_quote_evidence=True))

    def test_recommendation_without_baseline_keeps_wall_clock(self):
        rec = [{'code': '000001', 'quote_cutoff': '20261208144600'}]
        self.assertIsNotNone(DataQualityMonitor.recommendation_freshness_reason(rec, self.now))
        rec[0]['quote_as_of'] = '2026-12-08T14:46:50'
        self.assertIsNone(DataQualityMonitor.recommendation_freshness_reason(rec, self.now))

    def test_december_eight_replay(self):
        # 2026-12-08 实盘：14:46 快照、14:51 交付；墙钟误判过期，方案2应放行。
        quotes = self.quotes.copy()
        quotes.attrs['expected_codes'] = 3
        quotes.attrs['universe_observed_at'] = '2026-12-08T14:46:00'
        quotes.attrs['universe_snapshot_id'] = 'u-1208'
        quotes.attrs['universe_source'] = 'akshare'
        quotes.attrs['universe_codes'] = ('000001', '000002', '000003')
        fresh, reason = DataQualityMonitor.fresh_quotes(
            quotes, self.now, as_of='2026-12-08T14:46:50', max_pipeline_seconds=360)
        self.assertIsNone(reason)
        self.assertEqual(len(fresh), 3)
        self.assertIsNone(DataQualityMonitor.universe_provenance_reason(quotes))


if __name__ == '__main__':
    unittest.main()
