import json
import tempfile
import unittest
from datetime import datetime, date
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
                 patch.object(calendar, 'beijing_now', return_value=datetime(2026, 11, 10, 14, 50)):
                self.assertTrue(calendar.is_trading_day_readonly(date(2026, 11, 10)))
                self.assertEqual(calendar.last_trading_day_readonly(date(2026, 11, 9)), date(2026, 11, 9))
            self.assertEqual(path.read_bytes(), before)

    def test_stale_calendar_is_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'calendar.json'
            path.write_text(json.dumps({'updated': '2026-09-01', 'years': {'2026': ['2026-11-10']}}), encoding='utf-8')
            with patch.object(calendar, '_CACHE_PATH', str(path)), \
                 patch.object(calendar, 'beijing_now', return_value=datetime(2026, 11, 10, 14, 50)):
                self.assertIsNone(calendar.is_trading_day_readonly(date(2026, 11, 10)))

    def test_complete_stale_year_is_reference_hint_without_rewrite(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'calendar.json'
            path.write_text(json.dumps({'updated': '2026-09-01', 'years': {
                '2026': ['2026-01-05', '2026-11-09', '2026-11-10', '2026-12-31']}}),
                encoding='utf-8')
            before = path.read_bytes()
            with patch.object(calendar, '_CACHE_PATH', str(path)):
                self.assertTrue(calendar.cached_trading_day_hint(date(2026, 11, 10)))
                self.assertFalse(calendar.cached_trading_day_hint(date(2026, 11, 11)))
            self.assertEqual(path.read_bytes(), before)

    def test_partial_stale_year_cannot_be_used_as_reference_hint(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'calendar.json'
            path.write_text(json.dumps({'updated': '2026-09-01', 'years': {
                '2026': ['2026-01-05', '2026-11-10']}}), encoding='utf-8')
            with patch.object(calendar, '_CACHE_PATH', str(path)):
                self.assertIsNone(calendar.cached_trading_day_hint(date(2026, 11, 10)))
