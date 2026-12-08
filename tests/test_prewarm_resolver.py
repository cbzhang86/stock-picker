"""日线预热的股票池解析：降级链必须逐级可查。

2026-12-06 的故障：read_universe 返回 None 就直接走 akshare 实时名册，
akshare 一抖动整个预热以「当前股票池为空或证券重复」失败。
这些用例钉住的是「快照 → 当日名册缓存 → 过期名册缓存 → 实时名册」这条链，
以及每一级都要在回执里留下 codes_source。
"""
import types
import unittest
from datetime import datetime
from unittest.mock import patch

from scripts.prewarm_v5_kline import DRY_RUN_DEFAULT_CODES, _resolve_codes


def fake_engine(today_codes=None, stale_codes=None):
    def read_codes_cache(ignore_expiry=False):
        return stale_codes if ignore_expiry else today_codes
    return types.SimpleNamespace(SH_PREFIXES=('600',), SZ_PREFIXES=('000', '300'),
                                 _read_codes_cache=read_codes_cache)


def fake_args(**kw):
    base = {'codes': None, 'dry_run': False, 'codes_limit': 0,
            'universe_db': 'data/cache/universe_v5.db'}
    base.update(kw)
    return types.SimpleNamespace(**base)


NOW = datetime(2026, 12, 6, 0, 40, 0)


class ResolveCodesTests(unittest.TestCase):
    def test_explicit_codes_win_and_are_normalised(self):
        codes, source = _resolve_codes(fake_args(codes='600000, 000001'), None, NOW)
        self.assertEqual(codes, ['000001', '600000'])
        self.assertEqual(source, 'explicit')

    def test_dry_run_defaults_respect_limit(self):
        codes, source = _resolve_codes(fake_args(dry_run=True, codes_limit=2), None, NOW)
        self.assertEqual(codes, list(DRY_RUN_DEFAULT_CODES[:2]))
        self.assertEqual(source, 'dry_run_defaults')

    def test_universe_snapshot_preferred(self):
        snapshot = {'codes': ['600000', '000001'], 'observed_at': NOW, 'source': 'akshare'}
        with patch('core.v5_universe_cache.read_universe', lambda *a, **k: snapshot):
            codes, source = _resolve_codes(fake_args(), fake_engine(['999999']), NOW)
        self.assertEqual(codes, ['000001', '600000'])
        self.assertEqual(source, 'universe_snapshot')

    def test_falls_back_to_today_roster_cache_when_snapshot_missing(self):
        with patch('core.v5_universe_cache.read_universe', lambda *a, **k: None):
            codes, source = _resolve_codes(fake_args(), fake_engine(['600000']), NOW)
        self.assertEqual(codes, ['600000'])
        self.assertEqual(source, 'codes_cache_today')

    def test_stale_roster_cache_beats_akshare(self):
        engine = fake_engine(today_codes=None, stale_codes=['600519'])
        with patch('core.v5_universe_cache.read_universe', lambda *a, **k: None), \
                patch('scripts.prewarm_v5_kline.fetch_current_codes',
                      side_effect=AssertionError('不该走到实时名册')):
            codes, source = _resolve_codes(fake_args(), engine, NOW)
        self.assertEqual(codes, ['600519'])
        self.assertEqual(source, 'codes_cache_stale')

    def test_snapshot_read_error_does_not_abort(self):
        def boom(*a, **k):
            raise ValueError('股票池快照不完整')
        with patch('core.v5_universe_cache.read_universe', boom):
            codes, source = _resolve_codes(fake_args(), fake_engine(['600000']), NOW)
        self.assertEqual((codes, source), (['600000'], 'codes_cache_today'))

    def test_akshare_only_when_every_cache_is_empty(self):
        with patch('core.v5_universe_cache.read_universe', lambda *a, **k: None), \
                patch('scripts.prewarm_v5_kline.fetch_current_codes',
                      lambda engine: ['300750']):
            codes, source = _resolve_codes(fake_args(), fake_engine(), NOW)
        self.assertEqual((codes, source), (['300750'], 'akshare_roster'))

    def test_all_sources_dead_raises_with_reason(self):
        with patch('core.v5_universe_cache.read_universe', lambda *a, **k: None), \
                patch('scripts.prewarm_v5_kline.fetch_current_codes',
                      side_effect=ConnectionError('Remote end closed connection')):
            with self.assertRaisesRegex(RuntimeError, '日线预热股票池为空'):
                _resolve_codes(fake_args(), fake_engine(), NOW)

    def test_codes_limit_truncates_resolved_codes(self):
        snapshot = {'codes': ['600000', '000001', '300750'], 'observed_at': NOW,
                    'source': 'akshare'}
        with patch('core.v5_universe_cache.read_universe', lambda *a, **k: snapshot):
            codes, source = _resolve_codes(fake_args(codes_limit=2), fake_engine(), NOW)
        self.assertEqual(codes, ['000001', '300750'])
        self.assertEqual(source, 'universe_snapshot')


if __name__ == '__main__':
    unittest.main()
# 注：ops_edit_file 会保留 mtime，等长改动可能命中陈旧 .pyc；改动后请核对实际执行的字节码。

