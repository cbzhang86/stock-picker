"""scripts/audit_benchmark_window.py 的单元测试（只读、无业务写入）。"""
from __future__ import annotations

import math
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts import audit_benchmark_window as audit  # noqa: E402


def _dates(count: int, start: str = "2026-01-01") -> list[str]:
    first = date.fromisoformat(start)
    return [date.fromordinal(first.toordinal() + i).isoformat()
            for i in range(count)]


class NormalizeDateTests(unittest.TestCase):
    def test_valid_forms(self):
        self.assertEqual(audit.normalize_date("2026-01-02"), "2026-01-02")
        self.assertEqual(audit.normalize_date(" 2026-01-02 "), "2026-01-02")
        self.assertEqual(audit.normalize_date("2026-01-02 09:30:00"), "2026-01-02")
        self.assertEqual(audit.normalize_date("2026-01-02T09:30:00"), "2026-01-02")
        self.assertEqual(audit.normalize_date(date(2026, 1, 2)), "2026-01-02")
        self.assertEqual(audit.normalize_date(datetime(2026, 1, 2, 15, 0)), "2026-01-02")

    def test_dirty_forms_are_dropped(self):
        for value in (None, "", "   ", "2026/01/02", "20260102", "2026-1-2",
                      "not-a-date", "2026-13-01", "2026-02-30", 20260102,
                      [], object()):
            with self.subTest(value=value):
                self.assertIsNone(audit.normalize_date(value))


class AuditCodeRecordsTests(unittest.TestCase):
    def test_empty_records(self):
        result = audit.audit_code_records("399300", [])
        self.assertEqual(result["available_trading_days"], 0)
        self.assertIsNone(result["latest_date"])
        self.assertFalse(result["meets_minimum"])
        self.assertEqual(result["gap_days"], 60)
        self.assertIn(audit.MISSING_VERDICT, result["verdict"])

    def test_dirty_dates_dropped(self):
        records = [
            ("2026-01-05", 10.0),
            ("2026/01/06", 11.0),
            ("", 12.0),
            (None, 13.0),
            ("2026-01-07T09:30:00", 14.0),
        ]
        result = audit.audit_code_records("000852", records)
        self.assertEqual(result["available_trading_days"], 2)
        self.assertEqual(result["latest_date"], "2026-01-07")
        self.assertEqual(result["dirty_dates"], 3)
        self.assertIn(audit.MISSING_VERDICT, result["verdict"])

    def test_invalid_close_dropped_via_core_numeric(self):
        records = [
            ("2026-01-05", 10.0),
            ("2026-01-06", math.nan),
            ("2026-01-07", math.inf),
            ("2026-01-08", None),
            ("2026-01-09", "not-a-number"),
            ("2026-01-12", 0),
            ("2026-01-13", -3.0),
            ("2026-01-14", True),
        ]
        result = audit.audit_code_records("399300", records)
        self.assertEqual(result["available_trading_days"], 1)
        self.assertEqual(result["invalid_close_rows"], 7)

    def test_duplicate_dates_counted_once(self):
        records = [("2026-01-05", 10.0), ("2026-01-05", 11.0), ("2026-01-06", 12.0)]
        result = audit.audit_code_records("399300", records)
        self.assertEqual(result["available_trading_days"], 2)

    def test_boundary_59_not_enough(self):
        records = [(day, 100.0 + i) for i, day in enumerate(_dates(59))]
        result = audit.audit_code_records("399300", records)
        self.assertEqual(result["available_trading_days"], 59)
        self.assertFalse(result["meets_minimum"])
        self.assertEqual(result["gap_days"], 1)
        self.assertIn(audit.MISSING_VERDICT, result["verdict"])

    def test_boundary_60_enough(self):
        records = [(day, 100.0 + i) for i, day in enumerate(_dates(60))]
        result = audit.audit_code_records("399300", records)
        self.assertEqual(result["available_trading_days"], 60)
        self.assertTrue(result["meets_minimum"])
        self.assertEqual(result["gap_days"], 0)
        self.assertIn("样本充足", result["verdict"])
        self.assertNotIn(audit.MISSING_VERDICT, result["verdict"])


class SummaryAndFormatTests(unittest.TestCase):
    def _text_info(self):
        return {"files_scanned": 3, "skipped_large": 0, "mentions": []}

    def test_overall_verdict_insufficient(self):
        records = {"399300": [(d, 1.0) for d in _dates(59)],
                   "000852": []}
        summary = audit.build_summary(
            ["399300", "000852"], records, {k: set() for k in records}, 60,
            ["kline_cache.db"], self._text_info(), [], Path("cache"), Path("reports"),
        )
        self.assertIn(audit.MISSING_VERDICT, summary["overall_verdict"])
        self.assertFalse(summary["benchmarks"][0]["meets_minimum"])

    def test_overall_verdict_sufficient(self):
        records = {code: [(d, 1.0) for d in _dates(60)]
                   for code in ("399300", "000852")}
        summary = audit.build_summary(
            list(records), records, {k: set() for k in records}, 60,
            ["kline_cache.db"], self._text_info(), [], Path("cache"), Path("reports"),
        )
        self.assertTrue(all(b["meets_minimum"] for b in summary["benchmarks"]))
        self.assertIn("样本充足", summary["overall_verdict"])

    def test_text_output_is_stable(self):
        records = {"399300": [(d, 1.0) for d in _dates(59)]}
        summary = audit.build_summary(
            ["399300"], records, {"399300": set()}, 60,
            ["kline_cache.db"], self._text_info(), [], Path("cache"), Path("reports"),
        )
        self.assertEqual(audit.format_text(summary), audit.format_text(summary))
        self.assertIn(audit.MISSING_VERDICT, audit.format_text(summary))
        self.assertIn("不能下结论", summary["overall_verdict"])
        self.assertTrue(any("代理" in note and "成交证据" in note for note in summary["notes"]))

    def test_scan_empty_cache_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            errors: list[str] = []
            records, sources, scanned = audit.scan_cache_databases(
                Path(tmp), ["399300"], errors
            )
            self.assertEqual(records["399300"], [])
            self.assertEqual(sources["399300"], set())
            self.assertEqual(scanned, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
