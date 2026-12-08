# -*- coding: utf-8 -*-
"""scripts/daily_job.py 尾盘单票分支（--time-mode tail）的离线单元测试。

产品口径（2026-12-06 定）：每天 14:50 出 1 只票，用户在 14:53–14:57 自己买入，
T+1 09:30 开盘卖出。这条分支是唯一「当天能成交」的指令来源，所以它的
时间窗口、非交易日守卫、回执三态必须钉死。

覆盖：
  1. _tail_due：14:44 不跑、14:45 跑、14:57 跑、14:58 不跑（收盘集合竞价）
  2. 非交易日 / 日历未知 → 拒绝，且一个子进程都不启动
  3. 窗口外启动 → 拒绝，且不启动子进程
  4. 子进程成功且给了票 → status=ready，回执里有代码/名称/卖出日/卡片 sha256
  5. 子进程成功但不出手 → status=cash，回执记录原因
  6. 子进程失败 → status=failed，且不假装有清单
  7. 回执写进 data/logs/daily_job_<YYYYMMDD>.log 的 V5_TAIL_PICK 行
"""

import json
import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

from scripts import daily_job as dj

LF = chr(10)


def _artifact(day, picks=None, note="带内 12 只，缩量最极端 1 只"):
    dec = {
        "version": 1, "decision_date": day, "snapshot_at": day + "T14:50:31",
        "gate_open": True, "gate_mkt": 0.8676, "gate_ma20": 0.8519,
        "pool_size": 3726, "band_size": 558, "note": note, "top_n": 1,
        "elapsed_total_s": 17.2, "exit_date": "2026-12-07",
        "picks": picks if picks is not None else [{
            "code": "603656", "name": "泰禾智能", "rank": 1, "price": 16.12,
            "ret1": 0.0025, "vr20": 0.0027, "amt20_yi": 0.534,
            "amt20_pct": 0.081, "amt_yi": 0.0031}],
    }
    return dec


class _Harness:
    """把 _run / 路径 / 日志目录全部搬到临时目录里。"""

    def __init__(self, day="2026-12-07", rc=0, dec=None):
        self.day = day
        self.rc = rc
        self.dec = dec
        self.calls = []
        self.order = []
        self.tmp = tempfile.TemporaryDirectory()
        self.tail_dir = os.path.join(self.tmp.name, "tail")
        os.makedirs(self.tail_dir, exist_ok=True)
        self.log_dir = os.path.join(self.tmp.name, "logs")

    def keep(self, case):
        """用完即删：不清理会刷一堆 TemporaryDirectory 的 ResourceWarning。"""
        case.addCleanup(self.tmp.cleanup)
        return self

    def path(self, day):
        return os.path.join(self.tail_dir, f"{day}.json")

    def write(self, day, dec):
        with open(self.path(day), "w", encoding="utf-8") as fh:
            json.dump(dec, fh, ensure_ascii=False)
        with open(os.path.join(self.tail_dir, f"{day}.md"), "w", encoding="utf-8") as fh:
            fh.write(f"# {day} 尾盘选股{chr(10)}")

    def run(self, script, extra_args=None, timeout_s=None, **kw):
        self.calls.append((script, timeout_s))
        self.order.append(script)
        if self.dec is not None:
            self.write(self.day, self.dec)
        return self.rc

    def stub_ledger(self, dec=None):
        self.order.append("ledger")
        return None

    def ledger(self):
        return os.path.join(self.tmp.name, "ledger.jsonl")

    def run_ledger(self, dec=None):
        """记一次账，但把账本与行情库都夹到临时目录里。

        真实账本是实盘对账的历史，用例写一行假数据就等于污染实盘证据。
        """
        return dj._tail_ledger(dec, ledger_path=self.ledger(),
                               db_path=os.path.join(self.tmp.name, "kline.db"))

    def patches(self, now):
        return [
            patch.object(dj, "_beijing_now", lambda: now),
            patch.object(dj, "LOG_DIR", self.log_dir),
            patch.object(dj, "_tail_artifact_path", self.path),
            patch.object(dj, "_run", self.run),
            # 账本必须打桩：否则每跑一次用例就往真实账本里记一笔 2026-12-07
            # 的假决策（2026-12-06 实际踩到过，账本里凭空多了一条 ready）。
            patch.object(dj, "_tail_ledger", self.stub_ledger),
        ]


def _enter(patches):
    for p in patches:
        p.start()


def _exit(patches):
    for p in reversed(patches):
        p.stop()


class TailDueTests(unittest.TestCase):
    def test_window_boundaries(self):
        cases = [((14, 44), False), ((14, 45), True), ((14, 50), True),
                 ((14, 57), True), ((14, 58), False), ((15, 30), False),
                 ((9, 35), False)]
        for (hh, mm), want in cases:
            with self.subTest(at="%02d:%02d" % (hh, mm)):
                self.assertIs(dj._tail_due(datetime(2026, 12, 7, hh, mm)), want)

    def test_buy_window_is_after_the_decision(self):
        # 决策 14:50 必须早于买入窗口 14:53–14:57，且卡片有效期不越过分集合竞价
        self.assertLess(dj.TAIL_PICK_START_HHMM, 1453)
        self.assertGreaterEqual(dj.TAIL_PICK_DEADLINE_HHMM, 1453)
        self.assertLessEqual(dj.TAIL_PICK_DEADLINE_HHMM, 1457)


class TailGuardTests(unittest.TestCase):
    def test_holiday_never_runs_the_child(self):
        # 节假日不是失败：rrule 是 MO-FR，春节国庆照常叫醒，这里必须安静退出。
        h = _Harness()
        h.keep(self)
        ps = h.patches(datetime(2026, 12, 7, 14, 50))
        _enter(ps)
        try:
            with patch("core.trading_calendar.is_trading_day_readonly", lambda day: False):
                rc = dj._run_tail_pick()
        finally:
            _exit(ps)
        self.assertEqual(rc, 0)
        self.assertEqual(h.calls, [])

    def test_unknown_calendar_is_a_failure_not_a_holiday(self):
        # 日历不可用时不能返回 0：判不出是不是交易日就等于没交付，必须让人看见。
        h = _Harness()
        h.keep(self)
        ps = h.patches(datetime(2026, 12, 7, 14, 50))
        _enter(ps)
        try:
            with patch("core.trading_calendar.is_trading_day_readonly", lambda day: None):
                rc = dj._run_tail_pick()
        finally:
            _exit(ps)
        self.assertEqual(rc, 1)
        self.assertEqual(h.calls, [])

    def test_outside_window_never_runs_the_child(self):
        h = _Harness()
        h.keep(self)
        ps = h.patches(datetime(2026, 12, 7, 15, 30))
        _enter(ps)
        try:
            with patch("core.trading_calendar.is_trading_day_readonly", lambda day: True):
                rc = dj._run_tail_pick()
        finally:
            _exit(ps)
        self.assertEqual(rc, 1)
        self.assertEqual(h.calls, [])


class TailLedgerTests(unittest.TestCase):
    """账本必须真的被调用，而且熔断要能从回执里看出来。"""

    def test_ledger_records_the_ready_decision(self):
        h = _Harness(dec=_artifact("2026-12-07"))
        h.keep(self)
        h.run_ledger(_artifact("2026-12-07"))
        from scripts.tail_ledger import load_ledger
        records = load_ledger(h.ledger())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "ready")
        self.assertEqual(records[0]["code"], "603656")

    def test_ledger_failure_does_not_break_the_card(self):
        h = _Harness(dec=_artifact("2026-12-07"))
        h.keep(self)
        # 账本路径指向一个目录：写入必然失败，但卡片已经落盘，不能因此返回非 0
        os.makedirs(h.ledger(), exist_ok=True)
        self.assertIsNone(h.run_ledger(_artifact("2026-12-07")))


class TailReceiptTests(unittest.TestCase):
    def _run(self, h, now, trading=True):
        ps = h.patches(now)
        _enter(ps)
        try:
            with patch("core.trading_calendar.is_trading_day_readonly", lambda day: trading):
                return dj._run_tail_pick()
        finally:
            _exit(ps)

    def _receipt(self, h, day="2026-12-07"):
        p = os.path.join(h.log_dir, "daily_job_%s.log" % day.replace("-", ""))
        with open(p, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("V5_TAIL_PICK "):
                    return json.loads(line[len("V5_TAIL_PICK "):])
        return None

    def test_ready_receipt_names_stock_and_exit_date(self):
        h = _Harness(dec=_artifact("2026-12-07"))
        h.keep(self)
        rc = self._run(h, datetime(2026, 12, 7, 14, 50))
        self.assertEqual(rc, 0)
        self.assertEqual([c[0] for c in h.calls], ["tail_pick.py"])
        self.assertEqual(h.calls[0][1], dj.TAIL_PICK_TIMEOUT_S)
        r = self._receipt(h)
        self.assertEqual(r["status"], "ready")
        self.assertEqual(r["codes"], ["603656"])
        self.assertEqual(r["names"], ["泰禾智能"])
        self.assertEqual(r["exit_date"], "2026-12-07")
        self.assertTrue(r["card_sha256"])
        self.assertIn("尾盘选股", r["card_text"])
        self.assertTrue(r["card_path"].endswith("2026-12-07.md"))

    def test_cash_receipt_keeps_the_reason(self):
        h = _Harness(dec=_artifact("2026-12-07", picks=[], note="择时闸门关闭，今日不出手"))
        h.keep(self)
        rc = self._run(h, datetime(2026, 12, 7, 14, 50))
        self.assertEqual(rc, 0)
        r = self._receipt(h)
        self.assertEqual(r["status"], "cash")
        self.assertEqual(r["codes"], [])
        self.assertIn("闸门关闭", r["reason"])

    def test_halted_decision_is_not_reported_as_cash(self):
        # 熔断与「今天没票」必须分开：混进 cash 里，复盘时看不出是被停掉的。
        dec = _artifact("2026-12-07", picks=[],
                        note="连续 10 笔跑输基准（阈值 10 笔），已熔断，等人工复核")
        dec["halted"] = True
        h = _Harness(dec=dec)
        h.keep(self)
        rc = self._run(h, datetime(2026, 12, 7, 14, 50))
        self.assertEqual(rc, 0)
        r = self._receipt(h)
        self.assertEqual(r["status"], "halted")
        self.assertIn("熔断", r["reason"])

    def test_ledger_settles_before_the_decision(self):
        """先结算上一笔、再出今天的票。

        反过来的话，昨天恰好攒满 10 笔跑输基准，今天照样会推票——熔断就成了摆设。
        """
        h = _Harness(dec=_artifact("2026-12-07"))
        h.keep(self)
        rc = self._run(h, datetime(2026, 12, 7, 14, 50))
        self.assertEqual(rc, 0)
        self.assertEqual(h.order[0], "ledger")
        self.assertEqual(h.order[1], "tail_pick.py")
        self.assertEqual(h.order.count("ledger"), 2)   # 决策前 + 记账后

    def test_child_failure_is_reported_as_failed(self):
        h = _Harness(rc=1, dec=None)
        h.keep(self)
        rc = self._run(h, datetime(2026, 12, 7, 14, 50))
        self.assertEqual(rc, 1)
        r = self._receipt(h)
        self.assertEqual(r["status"], "failed")
        self.assertEqual(r["codes"], [])
        self.assertIsNone(r["card_text"])


if __name__ == "__main__":
    unittest.main()