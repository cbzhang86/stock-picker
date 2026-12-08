# -*- coding: utf-8 -*-
"""尾盘单票账本的单元测试（2026-12-06）。

覆盖产品定义第六条的三种验收，一条一个类：
  1. 每天必有一条记录，出票/不出手都要留痕 → DecisionRecordTests / LedgerIoTests
  2. T+1 开盘对账、20 笔后偏差 < 40% → SettleTests
  3. 连续 10 笔跑输基准自动停推、人工复核可恢复 → HaltTests

另有一条是这套东西的地基：成本只能从 core/costs.py 取一份，账本里不许再写死第二份。
"""
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from core.trading_calendar import beijing_now

from scripts import tail_ledger as tl


def _pick(code="603656", name="泰禾智能", price=16.12):
    return {"code": code, "name": name, "price": price, "vr20": 0.004,
            "ret1": 0.0025, "amt20_yi": 0.534, "amt20_pct": 0.11, "amt_yi": 0.21}


def _card(day="2026-12-03", picks=None, exit_date="2026-12-04", **kw):
    dec = {
        "decision_date": day,
        "snapshot_at": day + "T14:50:38",
        "gate_open": True,
        "gate_mkt": 0.8676,
        "gate_ma20": 0.8519,
        "pool_size": 3726,
        "band_size": 558,
        "note": "带内 558 只，缩量最极端 1 只",
        "top_n": 1,
        "exit_date": exit_date if (picks if picks is not None else [_pick()]) else None,
    }
    dec["picks"] = [_pick()] if picks is None else list(picks)
    dec.update(kw)
    return dec


class _Tmp(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.ledger = os.path.join(self._dir.name, "ledger.jsonl")

    def _db(self, rows):
        path = os.path.join(self._dir.name, "kline.db")
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE kline_cache (code TEXT, date TEXT, open REAL, close REAL)")
        con.executemany("INSERT INTO kline_cache VALUES (?,?,?,?)", rows)
        con.commit()
        con.close()
        return path


class CostTests(unittest.TestCase):
    def test_cost_comes_from_the_single_source(self):
        cost = tl.round_trip_cost()
        self.assertAlmostEqual(cost, 0.00311, places=6)

    def test_explicit_costs_are_respected(self):
        fake = {"slippage": 0.0, "commission_rate": 0.0,
                "stamp_duty": 0.0, "transfer_fee": 0.0}
        self.assertEqual(tl.round_trip_cost(fake), 0.0)


class DecisionRecordTests(_Tmp):
    def test_ready_card_becomes_one_trade(self):
        rec = tl.record_decision(_card(), path=self.ledger)
        self.assertEqual(rec["status"], "ready")
        self.assertEqual(rec["code"], "603656")
        self.assertAlmostEqual(rec["buy_px"], 16.12)
        self.assertIsNone(rec["net_ret"])

    def test_cash_card_still_gets_a_record(self):
        # 不出手也必须留痕：否则"连续 5 个交易日不断档"根本没法验。
        rec = tl.record_decision(_card(picks=[], note="择时闸门关闭，今日不出手"),
                                 path=self.ledger)
        self.assertEqual(rec["status"], "cash")
        self.assertIn("闸门关闭", rec["note"])
        self.assertIsNone(rec["code"])

    def test_error_card_is_failed_not_cash(self):
        rec = tl.decision_record(_card(picks=[], error="日线窗口不覆盖该日期"))
        self.assertEqual(rec["status"], "failed")

    def test_halted_flag_wins_over_picks(self):
        rec = tl.decision_record(_card(halted=True))
        self.assertEqual(rec["status"], "halted")

    def test_same_day_rerun_overwrites_instead_of_appending(self):
        # 补跑/重跑同一天卡片是常态，账本不能一天记两条。
        tl.record_decision(_card(), path=self.ledger)
        tl.record_decision(_card(picks=[_pick(code="600000", name="浦发银行")]),
                           path=self.ledger)
        records = tl.load_ledger(self.ledger)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["code"], "600000")

    def test_missing_date_is_refused(self):
        with self.assertRaises(ValueError):
            tl.record_decision(_card(day=""), path=self.ledger)


class LedgerIoTests(_Tmp):
    def test_missing_ledger_reads_as_empty(self):
        self.assertEqual(tl.load_ledger(self.ledger), [])

    def test_bad_lines_are_skipped_not_fatal(self):
        with open(self.ledger, "w", encoding="utf-8") as fh:
            fh.write('{"type": "decision", "decision_date": "2026-12-03"}' + chr(10))
            fh.write("{一半行" + chr(10))
            fh.write("" + chr(10))
        self.assertEqual(len(tl.load_ledger(self.ledger)), 1)

    def test_write_is_lf_and_leaves_no_tmp(self):
        tl.write_ledger([{"type": "decision", "decision_date": "2026-12-03"}], self.ledger)
        with open(self.ledger, "rb") as fh:
            raw = fh.read()
        self.assertNotIn(b"\r", raw)
        self.assertFalse(os.path.exists(self.ledger + ".tmp"))


class SettleTests(_Tmp):
    def _seed(self):
        tl.record_decision(_card(), path=self.ledger)

    def test_net_is_gross_minus_round_trip_cost(self):
        self._seed()
        db = self._db([("603656", "2026-12-04", 16.23, 16.10)])
        records, done = tl.settle(tl.load_ledger(self.ledger), db_path=db)
        self.assertEqual(done, 1)
        rec = records[0]
        gross = 16.23 / 16.12 - 1.0
        self.assertAlmostEqual(rec["gross_ret"], round(gross, 6), places=6)
        self.assertAlmostEqual(rec["net_ret"], round(gross - tl.round_trip_cost(), 6),
                               places=6)
        self.assertEqual(rec["sell_px"], 16.23)

    def test_missing_open_price_stays_pending(self):
        self._seed()
        db = self._db([("603656", "2026-12-03", 16.00, 16.12)])
        records, done = tl.settle(tl.load_ledger(self.ledger), db_path=db)
        self.assertEqual(done, 0)
        self.assertIsNone(records[0]["net_ret"])

    def test_zero_open_is_not_a_price(self):
        self._seed()
        db = self._db([("603656", "2026-12-04", 0.0, 16.10)])
        records, done = tl.settle(tl.load_ledger(self.ledger), db_path=db)
        self.assertEqual(done, 0)

    def test_cash_day_is_never_settled(self):
        tl.record_decision(_card(picks=[]), path=self.ledger)
        db = self._db([("603656", "2026-12-04", 16.23, 16.10)])
        records, done = tl.settle(tl.load_ledger(self.ledger), db_path=db)
        self.assertEqual(done, 0)

    def test_settling_twice_does_not_double_count(self):
        self._seed()
        db = self._db([("603656", "2026-12-04", 16.23, 16.10)])
        records, _ = tl.settle(tl.load_ledger(self.ledger), db_path=db)
        tl.write_ledger(records, self.ledger)
        records, done = tl.settle(tl.load_ledger(self.ledger), db_path=db)
        self.assertEqual(done, 0)
        self.assertEqual(records[0]["sell_px"], 16.23)


class HaltTests(_Tmp):
    def _run(self, nets, day0=1):
        """按给定净收益序列造账本（一天一笔）。"""
        records = []
        for i, net in enumerate(nets):
            records.append({"type": "decision", "decision_date": "2026-12-%02d" % (day0 + i),
                            "status": "ready", "code": "603656", "buy_px": 10.0,
                            "exit_date": "2026-12-%02d" % (day0 + i + 1),
                            "net_ret": net})
        return records

    def test_ten_losing_trades_halt(self):
        # -1% 比基准 -0.4219% 还差，10 笔连负 → 连负口径直接熔断
        state = tl.halt_state(self._run([-0.01] * 10))
        self.assertTrue(state["halted"])
        self.assertEqual(state["streak"], 10)
        self.assertIn("跑输基准", state["reason"])
        # reason 只描述「哪里不对」；「已熔断、等人工复核」由卡片/回执自己拼，
        # 不然会叠成「已熔断：…已熔断，等人工复核」
        self.assertNotIn("已熔断", state["reason"])
        self.assertFalse(state["watch"])

    def test_nine_is_not_enough(self):
        self.assertFalse(tl.halt_state(self._run([-0.01] * 9))["halted"])

    def test_a_win_resets_the_streak(self):
        state = tl.halt_state(self._run([-0.01] * 9 + [0.02] + [-0.01] * 3))
        self.assertFalse(state["halted"])
        self.assertEqual(state["streak"], 3)

    def test_manual_reset_clears_the_count_without_deleting_history(self):
        records = self._run([-0.01] * 10)
        self.assertTrue(tl.halt_state(records)["halted"])
        records.append({"type": "manual_reset", "at": "2026-12-20T09:00:00",
                        "note": "复核后继续"})
        self.assertFalse(tl.halt_state(records)["halted"])
        self.assertEqual(len([r for r in records if r.get("net_ret") is not None]), 10)

    def test_reset_requires_a_note(self):
        with self.assertRaises(ValueError):
            tl.manual_reset(note="  ", path=self.ledger)

    def test_losing_money_but_beating_the_benchmark_only_warns(self):
        # 市场隔夜本身在跌，我们跌得更少 —— 这是常态，不是失灵，不该拦推荐。
        state = tl.halt_state(self._run([-0.001] * 12))
        self.assertFalse(state["halted"])
        self.assertTrue(state["watch"])
        self.assertEqual(state["net_streak"], 12)
        self.assertEqual(state["streak"], 0)

    def test_window_catches_a_drift_the_streak_cannot_see(self):
        # 一负一正、从不到 10 连负，但 20 笔平均跑输 0.178 个百分点 → 窗口口径该出手
        state = tl.halt_state(self._run([-0.02, 0.008] * 10))
        self.assertTrue(state["halted"])
        self.assertEqual(state["streak"], 0)      # 最后一笔是正的，连负口径看不见
        self.assertIn("平均跑输基准", state["reason"])
        self.assertLess(state["excess_mean"], tl.HALT_EXCESS_FLOOR)

    def test_window_needs_a_full_window_before_it_speaks(self):
        state = tl.halt_state(self._run([-0.02, 0.008] * 9 + [-0.02]))
        self.assertFalse(state["halted"])
        self.assertIsNone(state["excess_mean"])

    def test_a_good_window_stays_off(self):
        # 每笔都比基准好 0.1 个百分点，20 笔满窗也远在 -0.10 之上；
        # 但绝对收益确实连亏 20 笔 —— 这正是「只告警不停推」的样子
        state = tl.halt_state(self._run([-0.0032] * 20))
        self.assertFalse(state["halted"])
        self.assertTrue(state["watch"])
        self.assertEqual(state["net_streak"], 20)
        self.assertGreater(state["excess_mean"], 0)


class SummaryTests(_Tmp):
    def test_counts_and_deviation(self):
        tl.record_decision(_card(day="2026-12-03"), path=self.ledger)
        tl.record_decision(_card(day="2026-12-04", picks=[], exit_date=None),
                           path=self.ledger)
        db = self._db([("603656", "2026-12-04", 16.23, 16.10)])
        records, _ = tl.settle(tl.load_ledger(self.ledger), db_path=db)
        s = tl.summarize(records)
        self.assertEqual((s["n_days"], s["n_ready"], s["n_cash"]), (2, 1, 1))
        self.assertEqual(s["n_trades"], 1)
        self.assertFalse(s["deviation_ready"])
        self.assertAlmostEqual(s["round_trip_cost"], 0.00311, places=6)

    def test_deviation_needs_twenty_trades(self):
        records = [{"type": "decision", "decision_date": "2026-12-%02d" % (i + 1),
                    "status": "ready", "code": "603656", "buy_px": 10.0,
                    "net_ret": 0.01} for i in range(20)]
        s = tl.summarize(records)
        self.assertTrue(s["deviation_ready"])
        self.assertGreater(s["deviation"], 0)

    def test_benchmark_is_the_pool_equal_weight_overnight(self):
        # 基准是「池内每天等权买一篮子、次日开盘全卖」的日均净收益（含成本），
        # 不是这条规则的历史成绩。旧值 +0.695%/笔 来自未剔一字板的样本，已作废。
        # 取闸门开启日那一档（生产只在闸门开启日出手，账本也只有那些天）。
        self.assertAlmostEqual(tl.EXPECTED_NET_PER_TRADE, -0.004219, places=9)

    def test_excess_is_in_percentage_points_and_deviation_uses_magnitude(self):
        flat = [{"type": "decision", "decision_date": "2026-12-%02d" % (i + 1),
                 "status": "ready", "code": "603656", "buy_px": 10.0,
                 "net_ret": 0.0} for i in range(20)]
        s = tl.summarize(flat)
        self.assertAlmostEqual(s["excess_ppt"], 0.4219, places=4)
        self.assertAlmostEqual(s["deviation"], 1.0, places=4)

    def test_worse_than_benchmark_gives_negative_excess(self):
        # 实盘 -0.60%/笔，池基准 -0.4219%/笔 → 超额 -0.1781 个百分点。
        # 分母取绝对值之后，偏差是负的（比基准差），符号不会翻转。
        recs = [{"type": "decision", "decision_date": "2026-12-%02d" % (i + 1),
                 "status": "ready", "code": "603656", "buy_px": 10.0,
                 "net_ret": -0.006} for i in range(20)]
        s = tl.summarize(recs)
        self.assertAlmostEqual(s["excess_ppt"], -0.1781, places=4)
        self.assertAlmostEqual(s["deviation"], -0.4221, places=4)

    def test_format_names_the_new_benchmark(self):
        text = tl.format_summary(tl.summarize([]))
        self.assertIn("池等权隔夜", text)
        self.assertIn("实盘超额", text)

    def test_format_is_human_readable(self):
        text = tl.format_summary(tl.summarize([]))
        self.assertIn("尾盘单票账本", text)
        self.assertIn("熔断计数", text)


class CliTests(_Tmp):
    def test_settle_subcommand_records_and_settles(self):
        card = os.path.join(self._dir.name, "2026-12-03.json")
        with open(card, "w", encoding="utf-8") as fh:
            json.dump(_card(), fh, ensure_ascii=False)
        db = self._db([("603656", "2026-12-04", 16.23, 16.10)])
        rc = tl.main(["settle", "--card", card, "--db", db,
                      "--ledger", self.ledger, "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(tl.load_ledger(self.ledger)), 1)
        self.assertEqual(tl.load_ledger(self.ledger)[0]["sell_px"], 16.23)

    def test_halted_ledger_exits_with_code_two(self):
        records = [{"type": "decision", "decision_date": "2026-12-%02d" % (i + 1),
                    "status": "ready", "code": "603656", "buy_px": 10.0,
                    "net_ret": -0.01} for i in range(10)]
        tl.write_ledger(records, self.ledger)
        self.assertEqual(tl.main(["stats", "--ledger", self.ledger]), 2)

    def test_missing_card_skips_recording_but_still_settles(self):
        # 19:35 的复盘任务每天都要结账。卡片缺失（交付断档）不该让这个过程
        # 直接返回 1 —— 那样昨天那笔就永远结不掉，熔断也永远数不起来。
        tl.record_decision(_card(day="2026-12-03"), path=self.ledger)
        db = self._db([("603656", "2026-12-04", 16.23, 16.10)])
        rc = tl.main(["settle", "--date", "2026-12-05", "--db", db,
                      "--ledger", self.ledger])
        self.assertEqual(rc, 0)
        self.assertEqual(tl.load_ledger(self.ledger)[0]["sell_px"], 16.23)

    def test_default_date_is_today(self):
        day = beijing_now().strftime("%Y-%m-%d")
        card = os.path.join(tl.TAIL_DIR, "%s.json" % day)
        self.assertEqual(tl._default_card(None), card)
        self.assertEqual(tl._default_card("2026-12-03"),
                         os.path.join(tl.TAIL_DIR, "2026-12-03.json"))


if __name__ == "__main__":
    unittest.main()
