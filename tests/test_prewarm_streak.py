"""预热回执的「连续成功天数」：验收条件要的是跨日累积，不是今天的状态。"""
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import prewarm_v5_kline as pw


def trading_day_only(holidays=()):
    """把 2026-12 的周末与指定日期判为非交易日，其余为交易日。"""
    blocked = {date.fromisoformat(day) for day in holidays}

    def _fn(day):
        day = day if isinstance(day, date) else date.fromisoformat(str(day))
        if day in blocked:
            return False
        return day.weekday() < 5

    return _fn


class ReceiptHistoryTests(unittest.TestCase):
    def test_first_receipt_starts_history(self):
        history = pw._receipt_history({}, '2026-12-04', success=True)
        self.assertEqual(history, {'2026-12-04': True})

    def test_history_accumulates_and_keeps_failures(self):
        previous = {'history': {'2026-12-03': False, '2026-12-04': True}}
        history = pw._receipt_history(previous, '2026-12-07', success=True)
        self.assertEqual(sorted(history), ['2026-12-03', '2026-12-04', '2026-12-07'])
        self.assertFalse(history['2026-12-03'])

    def test_legacy_receipt_seeds_its_own_outcome(self):
        """升级前写的回执没有 history 字段，只有 date/success。"""
        history = pw._receipt_history(
            {'date': '2026-12-04', 'success': True}, '2026-12-07', success=True)
        self.assertEqual(sorted(history), ['2026-12-04', '2026-12-07'])

    def test_stale_entries_are_pruned(self):
        previous = {'history': {'2026-06-01': True, '2026-12-04': True}}
        history = pw._receipt_history(previous, '2026-12-07', success=True)
        self.assertEqual(sorted(history), ['2026-12-04', '2026-12-07'])

    def test_rerun_same_day_overwrites(self):
        previous = {'history': {'2026-12-07': False}}
        history = pw._receipt_history(previous, '2026-12-07', success=True)
        self.assertEqual(history, {'2026-12-07': True})


class SuccessStreakTests(unittest.TestCase):
    def test_counts_consecutive_successes_across_weekend(self):
        history = {'2026-12-02': True, '2026-12-03': True, '2026-12-04': True}
        self.assertEqual(
            pw._success_streak(history, '2026-12-04', trading_day_fn=trading_day_only()), 3)

    def test_stops_at_a_failed_day(self):
        history = {'2026-12-02': True, '2026-12-03': False, '2026-12-04': True}
        self.assertEqual(
            pw._success_streak(history, '2026-12-04', trading_day_fn=trading_day_only()), 1)

    def test_missing_day_breaks_the_streak(self):
        history = {'2026-12-02': True, '2026-12-04': True}
        self.assertEqual(
            pw._success_streak(history, '2026-12-04', trading_day_fn=trading_day_only()), 1)

    def test_non_trading_days_are_skipped_not_counted(self):
        history = {'2026-12-03': True, '2026-12-04': True}
        self.assertEqual(
            pw._success_streak(history, '2026-12-06', trading_day_fn=trading_day_only()), 2)

    def test_unknown_calendar_stops_counting(self):
        history = {'2026-12-03': True, '2026-12-04': True}
        self.assertEqual(
            pw._success_streak(history, '2026-12-04', trading_day_fn=lambda day: None), 0)

    def test_calendar_error_keeps_what_was_counted(self):
        history = {'2026-12-03': True, '2026-12-04': True}
        calls = []

        def _fn(day):
            calls.append(day)
            if len(calls) > 2:
                raise RuntimeError('日历挂了')
            return True

        self.assertEqual(pw._success_streak(history, '2026-12-04', trading_day_fn=_fn), 2)


class ReceiptStreakPersistenceTests(unittest.TestCase):
    def test_receipt_keeps_streak_across_overwrites(self):
        directory = tempfile.mkdtemp(prefix='prewarm_streak_')
        path = os.path.join(directory, 'v5_kline_prewarm.json')
        fn = trading_day_only()
        days = ['2026-12-02', '2026-12-03', '2026-12-04']
        # 先把真函数抓出来：patch 之后再取 pw._success_streak 拿到的是桩，会自己调自己。
        original = pw._success_streak

        def _fake(history, day, **kw):
            return original(history, day, trading_day_fn=fn)

        with patch.object(pw, '_success_streak', _fake):
            for index, day in enumerate(days, start=1):
                receipt = pw.write_receipt(
                    path, success=True, required_date=day, codes=2, bars=10,
                    started_at='2026-12-02T15:00:00', finished_at='2026-12-02T15:01:00',
                    sources=['baostock'], errors=[], status='written')
                self.assertEqual(receipt['success_streak'], index)
        saved = json.loads(Path(path).read_text(encoding='utf-8'))
        self.assertEqual(list(saved['history']),
                         ['2026-12-02', '2026-12-03', '2026-12-04'])
        self.assertEqual(saved['success_streak'], 3)

    def test_failed_day_keeps_history_but_drops_streak(self):
        directory = tempfile.mkdtemp(prefix='prewarm_streak_fail_')
        path = os.path.join(directory, 'v5_kline_prewarm.json')
        fn = trading_day_only()
        original = pw._success_streak

        def _fake(history, day, **kw):
            return original(history, day, trading_day_fn=fn)

        with patch.object(pw, '_success_streak', _fake):
            pw.write_receipt(
                path, success=True, required_date='2026-12-03', codes=2, bars=10,
                started_at='a', finished_at='b', sources=['baostock'], errors=[],
                status='written')
            failed = pw.write_receipt(
                path, success=False, required_date='2026-12-04', codes=2, bars=0,
                started_at='a', finished_at='b', sources=['baostock'],
                errors=['boom'], status='failed')
        self.assertEqual(failed['success_streak'], 0)
        saved = json.loads(Path(path).read_text(encoding='utf-8'))
        self.assertEqual(sorted(saved['history']), ['2026-12-03', '2026-12-04'])
        self.assertFalse(saved['history']['2026-12-04'])


if __name__ == '__main__':
    unittest.main()
