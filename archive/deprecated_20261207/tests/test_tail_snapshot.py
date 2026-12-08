# -*- coding: utf-8 -*-
"""scripts/tail_snapshot.py 的离线单元测试（2026-12-06 新增）。

只测形状与落库契约：不联网、不读生产库。
覆盖：
  1. prepare_frame：补齐 store_snapshot 要求的列、丢掉价格/量/额全空的行、
     code 补零、去重、expected_codes 落到 attrs
  2. decision_eligible：14:45 起算、14:57 之前为止（与 eod_stock_picker 同口径）
  3. save_snapshot：真的往临时库里写一行，回执含 rows / decision_eligible
  4. snapshot_live 的 saver：正常调用、异常被吞（落库失败不许挡住出票）、
     为空时不调用
"""

import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts import tail_pick as tp  # noqa: E402
from scripts import tail_snapshot as ts  # noqa: E402


def _raw(n=3, **overrides):
    """造一个接近 DataEngine.get_all_quotes() 原样的帧（含盘口与逐行接收时间）。"""
    rows = []
    for i in range(n):
        rows.append({
            "code": "6000%02d" % i,
            "name": "票%d" % i,
            "price": 10.0 + i,
            "pre_close": 9.9 + i,
            "volume": 1e6,
            "amount": 1e7,
            "quote_time": "20261204145000",
            "quote_received_at": "2026-12-04T14:50:00.000000",
            "bid1_price": 10.0 + i,
            "bid1_qty_raw": 100.0,
            "ask1_price": 10.01 + i,
            "ask1_qty_raw": 200.0,
        })
    frame = pd.DataFrame(rows)
    for key, value in overrides.items():
        frame[key] = value
    frame.attrs["expected_codes"] = n
    return frame


class PrepareFrameTests(unittest.TestCase):
    def test_fills_missing_receipt_columns(self):
        frame = _raw()
        frame = frame.drop(columns=["quote_time", "bid1_price"])
        frame.loc[0, "bid1_price"] = float("nan")  # 被 drop 掉，重建后由 prepare 补 NaN
        out = ts.prepare_frame(frame, datetime(2026, 12, 4, 14, 50, 3))
        for column in ts._REQUIRED:
            self.assertIn(column, out.columns)
        self.assertEqual(out.loc[0, "quote_time"], "20261204145003")

    def test_drops_rows_without_price_volume_amount(self):
        frame = _raw()
        frame.loc[1, "price"] = float("nan")
        frame.loc[2, "volume"] = None
        out = ts.prepare_frame(frame, datetime(2026, 12, 4, 14, 50, 3))
        self.assertEqual(list(out["code"]), ["600000"])

    def test_empty_after_filtering_raises(self):
        frame = _raw()
        frame["price"] = float("nan")
        with self.assertRaises(ValueError):
            ts.prepare_frame(frame, datetime(2026, 12, 4, 14, 50, 3))

    def test_rejects_empty_frame(self):
        with self.assertRaises(ValueError):
            ts.prepare_frame(pd.DataFrame(), datetime(2026, 12, 4, 14, 50, 3))

    def test_rejects_non_datetime_snapshot_time(self):
        with self.assertRaises(ValueError):
            ts.prepare_frame(_raw(), "2026-12-04T14:50:03")

    def test_zero_fills_codes_and_dedups(self):
        frame = _raw()
        frame["code"] = ["1", "000001", "2"]
        out = ts.prepare_frame(frame, datetime(2026, 12, 4, 14, 50, 3))
        self.assertEqual(list(out["code"]), ["000001", "000002"])

    def test_expected_codes_comes_from_the_raw_frame(self):
        frame = _raw()
        frame.attrs["expected_codes"] = 5222
        out = ts.prepare_frame(frame, datetime(2026, 12, 4, 14, 50, 3))
        self.assertEqual(out.attrs["expected_codes"], 5222)

    def test_expected_codes_falls_back_to_row_count(self):
        frame = _raw()
        frame.attrs.pop("expected_codes")
        out = ts.prepare_frame(frame, datetime(2026, 12, 4, 14, 50, 3))
        self.assertEqual(out.attrs["expected_codes"], 3)


class DecisionEligibleTests(unittest.TestCase):
    def test_window_boundaries(self):
        self.assertFalse(ts.decision_eligible(datetime(2026, 12, 4, 14, 44, 59)))
        self.assertTrue(ts.decision_eligible(datetime(2026, 12, 4, 14, 45, 0)))
        self.assertTrue(ts.decision_eligible(datetime(2026, 12, 4, 14, 50, 3)))
        self.assertTrue(ts.decision_eligible(datetime(2026, 12, 4, 14, 56, 59)))
        self.assertFalse(ts.decision_eligible(datetime(2026, 12, 4, 14, 57, 0)))
        self.assertFalse(ts.decision_eligible(datetime(2026, 12, 4, 15, 10, 0)))

    def test_non_datetime_is_not_eligible(self):
        self.assertFalse(ts.decision_eligible("2026-12-04T14:50:00"))


class SaveSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "intraday.db")

    def test_writes_rows_and_reports_eligibility(self):
        stored = ts.save_snapshot(_raw(), datetime(2026, 12, 4, 14, 50, 3),
                                  db_path=self.db, scheduler_run_id="tail_test")
        self.assertEqual(stored["rows"], 3)
        self.assertTrue(stored["decision_eligible"])
        self.assertEqual(stored["db"], self.db)

    def test_late_snapshot_is_not_decision_eligible(self):
        stored = ts.save_snapshot(_raw(), datetime(2026, 12, 4, 15, 10, 0),
                                  db_path=self.db, scheduler_run_id="tail_test")
        self.assertFalse(stored["decision_eligible"])

    def test_second_call_same_time_is_idempotent_enough(self):
        at = datetime(2026, 12, 4, 14, 50, 3)
        ts.save_snapshot(_raw(), at, db_path=self.db, scheduler_run_id="a")
        with self.assertRaises(Exception):
            # received_at 是主键：同一时刻重复落库必须报错，不能静默覆盖
            ts.save_snapshot(_raw(), at, db_path=self.db, scheduler_run_id="b")


class VolumeUnitTests(unittest.TestCase):
    """落库前必须把混单位的成交量归一成股，并把 volume_unit 记成 shares。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "intraday.db")

    def test_prepare_frame_converts_hand_to_shares(self):
        frame = _raw()
        frame["code"] = ["600000", "688001", "600002"]
        frame["price"] = [10.0, 10.0, 10.0]
        frame["volume"] = [1e4, 1e4, 1e4]
        frame["amount"] = [1e4 * 10.0 * 100.0, 1e4 * 10.0, 1e4 * 10.0 * 100.0]
        out = ts.prepare_frame(frame, datetime(2026, 12, 4, 14, 50, 3))
        by_code = dict(zip(out["code"], out["volume"]))
        self.assertAlmostEqual(by_code["688001"], 1e4)   # 科创板本来就是股
        self.assertAlmostEqual(by_code["600000"], 1e6)   # 手 ×100

    def test_saved_snapshot_is_marked_as_shares(self):
        import sqlite3
        from contextlib import closing

        ts.save_snapshot(_raw(), datetime(2026, 12, 4, 14, 50, 3),
                         db_path=self.db, scheduler_run_id="tail_test")
        with closing(sqlite3.connect(self.db)) as conn:
            unit = conn.execute("select volume_unit from intraday_snapshots_v5").fetchone()[0]
            amount_unit = conn.execute("select amount_unit from intraday_snapshots_v5").fetchone()[0]
        self.assertEqual(unit, "shares")
        self.assertEqual(amount_unit, "CNY_from_10000_CNY")

class SnapshotLiveSaverTests(unittest.TestCase):
    def _patches(self, frame, now):
        import core.ashare_session as session
        import core.data_engine as engine

        class _FakeEngine:
            def __init__(self, *args, **kwargs):
                pass

            def get_all_quotes(self):
                return frame

        return [
            patch.object(tp, "is_trading_day_readonly", lambda day=None: True),
            patch.object(tp, "beijing_now", lambda: now),
            patch.object(session, "continuous_session_end", lambda n: datetime(2026, 12, 4, 15, 0)),
            patch.object(engine, "DataEngine", _FakeEngine),
            patch.object(engine, "close_thread_conns", lambda: None),
        ]

    def test_saver_receives_raw_frame_and_time(self):
        now = datetime(2026, 12, 4, 14, 50, 3)
        seen = {}

        def saver(frame, received):
            seen["columns"] = list(frame.columns)
            seen["received"] = received

        for p in self._patches(_raw(), now):
            p.start()
            self.addCleanup(p.stop)
        df, received = tp.snapshot_live(saver=saver)
        self.assertIn("bid1_price", seen["columns"])  # 原始帧，不是裁剪后的 _SNAP_COLUMNS
        self.assertEqual(seen["received"], now)
        self.assertEqual(received, now.isoformat())
        self.assertEqual(list(df.columns), tp._SNAP_COLUMNS)

    def test_saver_exception_does_not_block_the_pick(self):
        now = datetime(2026, 12, 4, 14, 50, 3)

        def boom(frame, received):
            raise RuntimeError("database is locked")

        for p in self._patches(_raw(), now):
            p.start()
            self.addCleanup(p.stop)
        df, received = tp.snapshot_live(saver=boom)
        self.assertEqual(len(df), 3)

    def test_no_saver_means_no_write(self):
        now = datetime(2026, 12, 4, 14, 50, 3)
        for p in self._patches(_raw(), now):
            p.start()
            self.addCleanup(p.stop)
        df, _ = tp.snapshot_live()
        self.assertEqual(len(df), 3)


if __name__ == "__main__":
    unittest.main()
