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
