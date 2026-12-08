import unittest
from datetime import datetime
from unittest.mock import Mock, patch
import pandas as pd
from core.data_engine import DataEngine


class UniverseFallbackTests(unittest.TestCase):
    def test_current_v5_snapshot_takes_precedence_over_legacy(self):
        engine = DataEngine.__new__(DataEngine)
        engine._all_codes = None
        engine._read_codes_cache = Mock()
        engine._update_source_status = Mock()
        snapshot = {'codes': ['600000'], 'snapshot_id': 'abc', 'source': 'test',
                    'observed_at': datetime(2026, 11, 16, 14, 20)}
        with patch('core.v5_universe_cache.read_universe', return_value=snapshot):
            self.assertEqual(engine._get_all_codes(), ['600000'])
        engine._read_codes_cache.assert_not_called()
        self.assertEqual(engine._universe_provenance['snapshot_id'], 'abc')

    def test_scheduled_run_refreshes_legacy_cache_and_records_provenance(self):
        engine = DataEngine.__new__(DataEngine)
        engine._all_codes = None
        engine._read_codes_cache = Mock(return_value=['600000'])
        engine._write_codes_cache = Mock()
        engine._update_source_status = Mock()
        engine.SH_PREFIXES = ('600', '601', '603', '605', '688')
        engine.SZ_PREFIXES = ('000', '001', '002', '003', '300', '301')
        listed = pd.DataFrame([
            {'code': '000001', 'code_name': '平安银行'},
            {'code': '600000', 'code_name': '浦发银行'},
        ])
        observed = datetime(2026, 12, 3, 14, 49)
        with patch.dict('os.environ', {'V5_SCHEDULER_RUN_ID': 'run-1'}, clear=False), \
             patch('core.v5_universe_cache.read_universe', return_value=None), \
             patch('akshare.stock_info_a_code_name', return_value=listed), \
             patch('core.v5_universe_cache.append_universe', return_value='fresh-id') as append, \
             patch('core.trading_calendar.beijing_now', return_value=observed):
            self.assertEqual(engine._get_all_codes(), ['000001', '600000'])
        engine._read_codes_cache.assert_not_called()
        append.assert_called_once()
        self.assertEqual(engine._universe_provenance['snapshot_id'], 'fresh-id')
        self.assertEqual(engine._universe_provenance['observed_at'], observed)

    def test_codes_cache_provenance_restores_traceable_snapshot(self):
        # 2026-12-07：prewarm_v5_universe.py 碰上 akshare 抖动时（当天 14:46 与
        # 14:48 连续两次 exit 1），股票池退化成 codes_cache。只要缓存里带着
        # 真实的采集时间与来源，就还原成一份可追溯快照，别直接熔断。
        import json
        import os
        import tempfile
        from datetime import datetime
        engine = DataEngine.__new__(DataEngine)
        engine._all_codes = None
        engine._update_source_status = Mock()
        now = datetime(2026, 12, 7, 14, 46)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'codes_cache.json')
            with open(path, 'w', encoding='utf-8') as fh:
                json.dump({'date': now.strftime('%Y-%m-%d'), 'codes': ['600000', '000001'],
                           'count': 2, 'observed_at': now.isoformat(timespec='seconds'),
                           'source': 'codes_cache'}, fh)
            engine._codes_cache_path = lambda: path
            with patch('core.data_engine.datetime') as fake_dt:
                fake_dt.now.return_value = now
                fake_dt.fromisoformat = datetime.fromisoformat
                provenance = engine._codes_cache_provenance()
        self.assertEqual(provenance['codes'], ['600000', '000001'])
        self.assertEqual(provenance['source'], 'codes_cache')
        self.assertTrue(provenance['snapshot_id'].startswith('codes_cache:'))

    def test_codes_cache_provenance_absent_for_old_or_bare_cache(self):
        # 缺观测时间（老格式）或超过 30 分钟一律不还原：宁可熔断，也不编造时点。
        import json
        import os
        import tempfile
        engine = DataEngine.__new__(DataEngine)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'codes_cache.json')
            with open(path, 'w', encoding='utf-8') as fh:
                json.dump({'date': '2026-12-07', 'codes': ['600000'], 'count': 1}, fh)
            engine._codes_cache_path = lambda: path
            self.assertIsNone(engine._codes_cache_provenance())

    def test_missing_volume_ratio_is_not_fabricated(self):
        self.assertIsNone(DataEngine._positive_float_opt(None))
        self.assertIsNone(DataEngine._positive_float_opt('0'))
        self.assertIsNone(DataEngine._positive_float_opt('nan'))
        self.assertEqual(DataEngine._positive_float_opt('1.2'), 1.2)

    def test_expired_list_remains_marked_after_provider_failure(self):
        engine = DataEngine.__new__(DataEngine)
        engine._all_codes = None
        engine._read_codes_cache = Mock(side_effect=[None, ['600000']])
        engine._update_source_status = Mock()
        with patch('core.v5_universe_cache.read_universe', return_value=None), \
             patch('akshare.stock_info_a_code_name', side_effect=RuntimeError('offline')), \
             patch('core.data_engine.time.sleep'):
            self.assertEqual(engine._get_all_codes(), ['600000'])
        self.assertIs(engine._universe_stale, True)
        self.assertEqual(engine._get_all_codes(), ['600000'])
        self.assertIs(engine._universe_stale, True)
