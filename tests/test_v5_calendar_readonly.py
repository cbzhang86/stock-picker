import json
import tempfile
import unittest
from datetime import datetime, date, timedelta
from pathlib import Path
from unittest.mock import patch
from core import trading_calendar as calendar


class ReadOnlyCalendarTests(unittest.TestCase):
    def test_read_does_not_rewrite_user_calendar(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'calendar.json'
            path.write_text(json.dumps({'updated': '2026-11-07', 'years': {'2026': ['2026-01-05', '2026-11-09', '2026-11-10', '2026-12-31']}}), encoding='utf-8')
            before = path.read_bytes()
            with patch.object(calendar, '_CACHE_PATH', str(path)), \
                 patch.object(calendar, '_RUNTIME_CACHE_PATH', str(Path(d) / 'runtime.json')), \
                 patch.object(calendar, 'beijing_now', return_value=datetime(2026, 11, 10, 14, 50)):
                self.assertTrue(calendar.is_trading_day_readonly(date(2026, 11, 10)))
                self.assertEqual(calendar.last_trading_day_readonly(date(2026, 11, 9)), date(2026, 11, 9))
            self.assertEqual(path.read_bytes(), before)

    def test_stale_calendar_is_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'calendar.json'
            path.write_text(json.dumps({'updated': '2026-09-01', 'years': {'2026': ['2026-11-10']}}), encoding='utf-8')
            with patch.object(calendar, '_CACHE_PATH', str(path)), \
                 patch.object(calendar, '_RUNTIME_CACHE_PATH', str(Path(d) / 'runtime.json')), \
                 patch.object(calendar, 'beijing_now', return_value=datetime(2026, 11, 10, 14, 50)):
                self.assertIsNone(calendar.is_trading_day_readonly(date(2026, 11, 10)))

    def test_complete_stale_year_is_reference_hint_without_rewrite(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'calendar.json'
            path.write_text(json.dumps({'updated': '2026-09-01', 'years': {
                '2026': ['2026-01-05', '2026-11-09', '2026-11-10', '2026-12-31']}}),
                encoding='utf-8')
            before = path.read_bytes()
            with patch.object(calendar, '_CACHE_PATH', str(path)), \
                 patch.object(calendar, '_RUNTIME_CACHE_PATH', str(Path(d) / 'runtime.json')):
                self.assertTrue(calendar.cached_trading_day_hint(date(2026, 11, 10)))
                self.assertFalse(calendar.cached_trading_day_hint(date(2026, 11, 11)))
            self.assertEqual(path.read_bytes(), before)

    def test_partial_stale_year_cannot_be_used_as_reference_hint(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'calendar.json'
            path.write_text(json.dumps({'updated': '2026-09-01', 'years': {
                '2026': ['2026-01-05', '2026-11-10']}}), encoding='utf-8')
            with patch.object(calendar, '_CACHE_PATH', str(path)), \
                 patch.object(calendar, '_RUNTIME_CACHE_PATH', str(Path(d) / 'runtime.json')):
                self.assertIsNone(calendar.cached_trading_day_hint(date(2026, 11, 10)))

    def test_fresh_runtime_snapshot_takes_precedence_without_touching_user_cache(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d) / 'calendar.json'
            runtime = Path(d) / 'runtime.json'
            runtime_days = [(date(2026, 1, 5) + timedelta(days=index)).isoformat()
                            for index in range(200)] + ['2026-11-10', '2026-12-31']
            base.write_text(json.dumps({'updated': '2026-09-01', 'years': {
                '2026': ['2026-01-05', '2026-12-31']}}), encoding='utf-8')
            runtime.write_text(json.dumps({'updated': '2026-11-10',
                'source': 'akshare.tool_trade_date_hist_sina',
                'years': {'2026': runtime_days}}), encoding='utf-8')
            before = base.read_bytes()
            with patch.object(calendar, '_CACHE_PATH', str(base)), \
                 patch.object(calendar, '_RUNTIME_CACHE_PATH', str(runtime)), \
                 patch.object(calendar, 'beijing_now', return_value=datetime(2026, 11, 10, 14, 50)):
                self.assertTrue(calendar.is_trading_day_readonly(date(2026, 11, 10)))
            self.assertEqual(base.read_bytes(), before)

    def test_runtime_refresh_is_atomic_and_leaves_user_cache_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d) / 'calendar.json'
            runtime = Path(d) / 'runtime.json'
            base.write_bytes(b'user-calendar')
            source_days = [date(2026, 1, 5) + timedelta(days=index) for index in range(200)]
            source_days.append(date(2026, 12, 31))
            summary = calendar.refresh_v5_runtime_calendar(
                path=runtime, now=datetime(2026, 12, 4, 0, 0),
                fetch_fn=lambda: {'trade_date': source_days})
            self.assertEqual(base.read_bytes(), b'user-calendar')
            saved = json.loads(runtime.read_text(encoding='utf-8'))
            self.assertEqual((summary['target_year_days'], saved['updated'], saved['source']),
                             (201, '2026-12-04', 'akshare.tool_trade_date_hist_sina'))

    def test_runtime_refresh_rejects_incomplete_source_without_publishing(self):
        with tempfile.TemporaryDirectory() as d:
            runtime = Path(d) / 'runtime.json'
            with self.assertRaisesRegex(ValueError, '未提供完整'):
                calendar.refresh_v5_runtime_calendar(
                    path=runtime, now=datetime(2026, 12, 4, 0, 0),
                    fetch_fn=lambda: {'trade_date': [date(2026, 1, 5), date(2026, 12, 31)]})
            self.assertFalse(runtime.exists())
