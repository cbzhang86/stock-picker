# -*- coding: utf-8 -*-
"""只读审计工具的单元测试（仅用标准库 unittest + tempfile）。

覆盖：空数据、脏数值(null/NaN)、样本边界、只读不改动源文件。
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.audit_maturity_closure import (
    MIN_RELEASE_VERIFIED_RUNS,
    audit as maturity_audit,
    build_report as maturity_build_report,
    load_acceptance,
    resolve_input,
    verdict_for,
)
from scripts.audit_pipeline_cost import (
    audit as cost_audit,
    scan_cache,
    scan_reports,
)


def _digest(path):
    data = Path(path).read_bytes()
    return hashlib.sha256(data).hexdigest(), len(data)


class TestMaturityClosure(unittest.TestCase):
    def test_empty_object_is_insufficient(self):
        report, verdict = maturity_audit(data={})
        self.assertEqual(verdict, 'insufficient')
        self.assertIn('production_ready', report)
        self.assertIn('样本不足', report)
        self.assertIn('报价代理成熟度（研究，不参与放行）', report)
        self.assertIn('真正的放行依据', report)

    def test_dirty_verified_runs_not_promoted(self):
        data = {
            'production_ready': True,
            'shadow_maturity': {
                'status': 'available', 'verified_runs': 999,
                'costs_applied': False, 'notice': '报价代理，不参与放行',
            },
            'model_challenger_maturity': {
                'status': 'verified', 'verified_runs': None,
                'costs_applied': True, 'notice': '脏样本',
            },
            'manual_execution_maturity': {
                'status': 'configured', 'notice': '账本已配置',
            },
        }
        report, verdict = maturity_audit(data=data)
        self.assertEqual(verdict, 'insufficient')
        self.assertIn('verified_runs: 缺失  <脏值/缺失>', report)
        self.assertIn('放行样本不足', report)
        self.assertIn('不参与放行', report)

    def test_nan_and_float_verified_runs(self):
        data = {
            'production_ready': True,
            'shadow_maturity': {'status': 'available', 'notice': '代理'},
            'model_challenger_maturity': {
                'status': 'verified', 'verified_runs': float('nan'),
                'costs_applied': True, 'notice': 'NaN 脏值',
            },
            'manual_execution_maturity': {'status': 'configured', 'notice': 'ok'},
        }
        _, verdict = maturity_audit(data=data)
        self.assertEqual(verdict, 'insufficient')
        data['model_challenger_maturity']['verified_runs'] = float(MIN_RELEASE_VERIFIED_RUNS)
        _, verdict = maturity_audit(data=data)
        self.assertEqual(verdict, 'execution_verified')

    def test_sample_boundary(self):
        base = {
            'production_ready': True,
            'shadow_maturity': {'status': 'available', 'notice': '代理'},
            'model_challenger_maturity': {
                'status': 'verified', 'costs_applied': True, 'notice': 'ok',
            },
            'manual_execution_maturity': {'status': 'configured', 'notice': 'ok'},
        }
        base['model_challenger_maturity']['verified_runs'] = MIN_RELEASE_VERIFIED_RUNS - 1
        self.assertEqual(verdict_for(base)[0], 'insufficient')
        base['model_challenger_maturity']['verified_runs'] = MIN_RELEASE_VERIFIED_RUNS
        self.assertEqual(verdict_for(base)[0], 'execution_verified')

    def test_shadow_never_upgrades_to_release(self):
        data = {
            'production_ready': False,
            'shadow_maturity': {
                'status': 'available', 'verified_runs': 1000,
                'costs_applied': True, 'notice': '代理样本极多',
            },
            'model_challenger_maturity': {'status': 'unavailable', 'notice': '无证据'},
            'manual_execution_maturity': {'status': 'not_configured', 'notice': '无账本'},
        }
        report, verdict = maturity_audit(data=data)
        self.assertEqual(verdict, 'insufficient')
        self.assertIn('production_ready 顶层开关未开启', report)

    def test_missing_file_is_non_blocking_and_resolve(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / 'none.json'
            report, verdict = maturity_audit(str(missing))
            self.assertEqual(verdict, 'insufficient')
            self.assertIn('读取验收数据失败', report)
            good = Path(tmp) / 'v5_production_acceptance.json'
            good.write_text('{"shadow_maturity": {"status": "available"}}', encoding='utf-8')
            self.assertEqual(resolve_input(str(good)), good)
            loaded = load_acceptance(str(good))
            self.assertEqual(loaded['shadow_maturity']['status'], 'available')

    def test_report_keeps_all_four_fields(self):
        data = {
            'production_ready': False,
            'shadow_maturity': {'status': 'available', 'verified_runs': 2,
                                'costs_applied': False, 'notice': 'n1'},
            'manual_execution_maturity': {'status': 'not_configured', 'notice': 'n2'},
            'model_challenger_maturity': {'status': 'unavailable', 'verified_runs': 0,
                                          'costs_applied': False, 'notice': 'n3'},
        }
        report = maturity_build_report(data, 'unit')
        for token in ('shadow_maturity', 'manual_execution_maturity',
                      'model_challenger_maturity', 'production_ready', 'n1', 'n2', 'n3'):
            self.assertIn(token, report)


class TestPipelineCost(unittest.TestCase):
    def test_empty_cache_and_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / 'cache'
            reports = Path(tmp) / 'reports'
            cache.mkdir()
            reports.mkdir()
            report, cache_scan, report_scan = cost_audit(str(cache), str(reports))
            self.assertEqual(cache_scan['total_db_bytes'], 0)
            self.assertEqual(report_scan['files_seen'], 0)
            self.assertIn('无有限样本', report)
            self.assertIn('最大贡献项: 无', report)

    def test_wal_and_kline_sizes(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / 'cache'
            reports = Path(tmp) / 'reports'
            cache.mkdir()
            reports.mkdir()
            (cache / 'kline_cache.db').write_bytes(b'x' * 1024)
            (cache / 'kline_cache.db-wal').write_bytes(b'y' * 256)
            (cache / 'other.db').write_bytes(b'z' * 64)
            scan = scan_cache(str(cache))
            self.assertEqual(scan['total_db_bytes'], 1024 + 64)
            self.assertEqual(scan['total_wal_bytes'], 256)
            kline = [e for e in scan['entries'] if e['is_kline'] and e['kind'] == 'db']
            self.assertEqual(len(kline), 1)
            report, _, _ = cost_audit(str(cache), str(reports))
            self.assertIn('最大贡献项: kline_cache.db', report)

    def test_dirty_timings_filtered_by_is_finite(self):
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp) / 'reports'
            reports.mkdir()
            (reports / 'run_context_a.json').write_text(json.dumps({
                'timings': {'total_seconds': 12.5, 'quotes_seconds': None,
                            'enrich_done_seconds': float('nan')},
            }), encoding='utf-8')
            (reports / 'run_context_b.json').write_text(json.dumps({
                'timings': {'total_seconds': float('inf'), 'quotes_seconds': 3.0},
            }), encoding='utf-8')
            (reports / 'run_context_c.json').write_text(json.dumps({
                'timings': 'not-a-dict',
            }), encoding='utf-8')
            scan = scan_reports(str(reports))
            self.assertEqual(scan['total']['n'], 1)
            self.assertAlmostEqual(scan['total']['max'], 12.5)
            self.assertEqual(scan['prep']['n'], 1)   # 只有 3.0 有效；None / NaN 被过滤
            self.assertEqual(scan['files_dirty'], 1)  # timings 非 dict
            self.assertEqual(scan['cold']['n'], 0)

    def test_cold_start_prewarm_keys_distribution(self):
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp) / 'reports'
            reports.mkdir()
            for i, value in enumerate((10.0, 20.0, 30.0)):
                (reports / f'run_context_{i}.json').write_text(json.dumps({
                    'timings': {'cold_start_seconds': value},
                }), encoding='utf-8')
            scan = scan_reports(str(reports))
            self.assertEqual(scan['cold']['n'], 3)
            self.assertAlmostEqual(scan['cold']['min'], 10.0)
            self.assertAlmostEqual(scan['cold']['p50'], 20.0)
            self.assertAlmostEqual(scan['cold']['max'], 30.0)
            report, _, _ = cost_audit(str(Path(tmp) / 'none'), str(reports))
            self.assertIn('冷启动/预热显式键最大值', report)

    def test_readonly_does_not_modify_source_files(self):
        """运行两个工具前后，源文件字节与 SHA-256 完全一致（含 sqlite/WAL）。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / 'cache'
            reports = root / 'reports'
            cache.mkdir()
            reports.mkdir()
            db = cache / 'kline_cache.db'
            con = sqlite3.connect(str(db))
            con.execute('CREATE TABLE t (x INTEGER)')
            con.execute('INSERT INTO t VALUES (1)')
            con.commit()
            con.close()
            wal = cache / 'kline_cache.db-wal'
            wal.write_bytes(b'wal-bytes')
            acc = root / 'v5_production_acceptance.json'
            acc.write_text(json.dumps({
                'production_ready': False,
                'shadow_maturity': {'status': 'available', 'verified_runs': 2,
                                    'costs_applied': False, 'notice': '代理'},
                'model_challenger_maturity': {'status': 'unavailable',
                                              'verified_runs': 0, 'costs_applied': False,
                                              'notice': '无'},
                'manual_execution_maturity': {'status': 'not_configured', 'notice': '无'},
            }), encoding='utf-8')
            ctx = reports / 'run_context_1.json'
            ctx.write_text(json.dumps({'timings': {'total_seconds': 1.25}}), encoding='utf-8')

            tracked = [db, wal, acc, ctx]
            before = {p: _digest(p) for p in tracked}
            maturity_audit(str(acc))
            cost_audit(str(cache), str(reports), probe_sqlite=True)
            after = {p: _digest(p) for p in tracked}
            self.assertEqual(before, after, '源文件在只读审计后被改动')
            # 不允许在缓存目录留下新的 -shm 文件
            self.assertEqual(sorted(p.name for p in cache.iterdir()),
                             sorted(['kline_cache.db', 'kline_cache.db-wal']))

    def test_bad_json_does_not_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp) / 'reports'
            reports.mkdir()
            (reports / 'run_context_bad.json').write_text('{broken', encoding='utf-8')
            scan = scan_reports(str(reports))
            self.assertEqual(scan['files_seen'], 0)
            self.assertTrue(scan['errors'])
            report, _, _ = cost_audit(str(Path(tmp) / 'none'), str(reports))
            self.assertIn('! run_context_bad.json', report)


if __name__ == '__main__':
    unittest.main(verbosity=2)
