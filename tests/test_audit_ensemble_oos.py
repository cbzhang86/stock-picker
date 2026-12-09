# -*- coding: utf-8 -*-
"""audit_ensemble_oos 单测：空数据、脏数值、分桶边界与只读约束。"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from scripts.audit_ensemble_oos import (  # noqa: E402
    BUCKET_GE, BUCKET_LT, BUCKET_MID, BUCKET_MISSING, INSUFFICIENT,
    audit, coverage_bucket, format_report, normalize_coverage,
)


def write_context(root, filename, ctx):
    reports = Path(root) / 'data' / 'reports'
    reports.mkdir(parents=True, exist_ok=True)
    (reports / filename).write_text(
        json.dumps(ctx, ensure_ascii=False, allow_nan=True), encoding='utf-8')


def make_context(date, coverage=None, ensemble=None):
    rec = {'code': '000001', 'score': 80.0}
    if coverage is not None:
        rec['expert_coverage'] = coverage
    return {
        'run_id': date.replace('-', ''),
        'date': date,
        'mode': 'short',
        'ensemble': ensemble,
        'recommended': [rec] if coverage is not None or ensemble is not None else [rec],
    }


class TestAuditEnsembleOos(unittest.TestCase):

    def test_empty_data_reports_insufficient(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = audit(Path(tmp))
        self.assertEqual(result['run_context']['run_context_files'], 0)
        self.assertEqual(result['run_context']['oos_sample_days'], 0)
        self.assertFalse(result['sufficient'])
        self.assertIn(INSUFFICIENT, result['conclusion'])
        for bucket in (BUCKET_LT, BUCKET_MID, BUCKET_GE, BUCKET_MISSING):
            self.assertEqual(result['run_context']['bucket_days'][bucket], 0)
            self.assertEqual(result['run_context']['bucket_recommendations'][bucket], 0)
        self.assertIn(INSUFFICIENT, format_report(result))

    def test_dirty_numbers_are_not_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            dirty = [None, float('nan'), float('inf'), 'abc', True, 1.5, -0.1]
            recs = [{'code': str(i), 'expert_coverage': v} for i, v in enumerate(dirty)]
            recs.append({'code': 'valid1', 'expert_coverage': 0.55})
            recs.append({'code': 'valid2', 'expert_coverage': '0.42'})
            write_context(tmp, 'run_context_20261201.json',
                          {'date': '2026-12-01', 'recommended': recs})
            result = audit(Path(tmp))
        ctx = result['run_context']
        self.assertEqual(ctx['recommendation_with_coverage'], 2)
        self.assertEqual(ctx['recommendation_missing_coverage'], len(dirty))
        self.assertEqual(ctx['bucket_recommendations'][BUCKET_MID], 2)
        self.assertEqual(ctx['bucket_recommendations'][BUCKET_MISSING], len(dirty))
        self.assertEqual(ctx['oos_sample_days'], 1)
        self.assertFalse(result['sufficient'])
        for bad in dirty:
            self.assertIsNone(normalize_coverage(bad))
            self.assertEqual(coverage_bucket(bad), BUCKET_MISSING)

    def test_bucket_boundaries(self):
        self.assertEqual(coverage_bucket(0.3999), BUCKET_LT)
        self.assertEqual(coverage_bucket(0.4), BUCKET_MID)
        self.assertEqual(coverage_bucket('0.4'), BUCKET_MID)
        self.assertEqual(coverage_bucket(0.5999), BUCKET_MID)
        self.assertEqual(coverage_bucket(0.6), BUCKET_GE)
        self.assertEqual(coverage_bucket(0.0), BUCKET_LT)
        self.assertEqual(coverage_bucket(1.0), BUCKET_GE)
        self.assertEqual(coverage_bucket(float('nan')), BUCKET_MISSING)

    def test_ensemble_day_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_context(tmp, 'run_context_20261201.json', make_context(
                '2026-12-01', 0.5,
                {'policy_enabled': True, 'conflict_action': 'drop',
                 'dropped': [{'code': '000002', 'confidence': 'conflict'}]}))
            write_context(tmp, 'run_context_20261202.json', make_context(
                '2026-12-02', 0.5,
                {'policy_enabled': True, 'conflict_action': 'shadow', 'dropped': []}))
            write_context(tmp, 'run_context_20261203.json', make_context(
                '2026-12-03', 0.5, None))
            result = audit(Path(tmp))
        ctx = result['run_context']
        self.assertEqual(ctx['ensemble_field_days'], 2)
        self.assertEqual(ctx['ensemble_enabled_days'], 2)
        self.assertEqual(ctx['dropped_days'], 1)
        self.assertEqual(ctx['conflict_days'], 1)
        self.assertEqual(ctx['shadow_days'], 1)

    def test_oos_sixty_days_is_sufficient_without_alpha_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            for day in range(1, 61):
                date = f'2026-11-{day:02d}' if day <= 30 else f'2026-12-{day - 30:02d}'
                write_context(tmp, f'run_context_{date.replace("-", "")}.json',
                              make_context(date, 0.5))
            result = audit(Path(tmp))
        ctx = result['run_context']
        self.assertEqual(ctx['oos_sample_days'], 60)
        self.assertEqual(ctx['bucket_days'][BUCKET_MID], 60)
        self.assertTrue(result['sufficient'])
        self.assertNotIn(INSUFFICIENT, result['conclusion'])
        self.assertIn('不推断策略收益', result['conclusion'])

    def test_five_db_rows_are_not_oos_samples_and_db_is_readonly(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_dir = Path(tmp) / 'data' / 'cache'
            db_dir.mkdir(parents=True, exist_ok=True)
            db = db_dir / 'events.db'
            conn = sqlite3.connect(str(db))
            try:
                conn.execute('CREATE TABLE events (date TEXT, expert_coverage REAL)')
                conn.executemany('INSERT INTO events VALUES (?, ?)',
                                 [('2026-12-01', 0.5)] * 5)
                conn.commit()
            finally:
                conn.close()
            before = db.read_bytes()
            result = audit(Path(tmp))
            self.assertEqual(db.read_bytes(), before)
        db_info = next(d for d in result['evidence_databases']
                       if d['path'] == 'data/cache/events.db')
        self.assertEqual(db_info['rows'], 5)
        self.assertEqual(db_info['coverage_days'], 1)
        self.assertEqual(result['run_context']['oos_sample_days'], 0)
        self.assertFalse(result['sufficient'])
        self.assertIn(INSUFFICIENT, result['conclusion'])

    def test_malformed_context_only_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp) / 'data' / 'reports'
            reports.mkdir(parents=True, exist_ok=True)
            (reports / 'run_context_bad.json').write_text('{not json', encoding='utf-8')
            write_context(tmp, 'run_context_20261201.json', make_context('2026-12-01', 0.5))
            result = audit(Path(tmp))
        self.assertEqual(result['run_context']['malformed_files'], 1)
        self.assertEqual(result['run_context']['oos_sample_days'], 1)
        self.assertTrue(any('解析失败' in w for w in result['warnings']))


if __name__ == '__main__':
    unittest.main()
