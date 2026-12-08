# -*- coding: utf-8 -*-
"""scripts/tail_pick.py 的离线单元测试（2026-12-06 新增）。

只测决策与渲染契约：不读数据库、不联网。
覆盖：
  1. 可交易过滤：当日零成交（volume=0 / amount=0）的票绝不进池——
     哪怕它的量比是 0（最小），不拦就会把一只没成交的票排到第一名
  2. 闸门关闭 → 不出手；闸门开启 → 取缩量最极端的那一只
  3. 池太小（行情不完整）/ 带内太少 → 当日不出手，且给出原因
  4. 日线窗口不覆盖该日期 → error 分支，不抛异常
  5. 卡片与终端文本：给的是「今天 14:53–14:57 买、明天 09:30 开盘卖」，
     没有金额/资金规模，也没有旧口径（+2% 止盈 / -2% 止损 / T+3）
  6. 落盘：{decision_date}.json 与 .md 都存在、重跑幂等、正文是裸 LF
  7. 排序键：默认带内加权分数最高（RANK_BY="score"），量比最小留作回退；
     算不出分数的票直接出带、绝不回填常数，渲染也要跟着换列
"""

import json
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from scripts import tail_pick as tp

LF = chr(10)


def _days(count=30, end="2026-12-03"):
    """取 end（含）往前 count 个工作日，作为面板日期轴。"""
    idx = pd.bdate_range(end=end, periods=count)
    return idx


def _codes(n=10):
    return ["6000%02d" % i for i in range(n)]


def _panel(n=10, days=None):
    """构造最小面板：净值稳步上涨、age/amt20 都够入池、成交额彼此可排序。

    每只票的 20 日均额按 1.0 / 1.1 / 1.2 … 递增，这样 amt20 分位不会全部打平，
    低流动性带（pct < 0.15）里必定只有最小的那一只。
    """
    idx = days if days is not None else _days()
    codes = _codes(n)
    base = np.linspace(10.0, 12.0, len(idx))
    close = pd.DataFrame({c: base for c in codes}, index=idx)
    vol = pd.DataFrame({c: np.full(len(idx), 1e6) for c in codes}, index=idx)
    amt = pd.DataFrame({c: np.full(len(idx), 1e8 * (1.0 + 0.1 * i))
                        for i, c in enumerate(codes)}, index=idx)
    ret1 = close.pct_change()
    mkt = (1 + ret1.mean(axis=1).fillna(0)).cumprod()
    return {
        "close": close, "vol": vol, "amt": amt, "ret1": ret1,
        "amt20": amt.rolling(20, min_periods=10).mean(),
        "vol20": vol.rolling(20, min_periods=10).mean(),
        "age": close.notna().cumsum(),
        "mkt": mkt, "ma20": mkt.rolling(20).mean(),
    }


def _snap(panel, *, target=None, target_vol=1e5, price_ratio=0.0, zero=None):
    """按面板最后一行的收盘价造一条快照。

    target：把这一只的成交量压到 target_vol（造出「缩量最极端」）
    zero：这一只当日零成交（volume=0、amount=0）
    price_ratio：全市场统一涨跌幅，用来把 T 日净值砸到 MA20 以下
    """
    codes = list(panel["close"].columns)
    last = panel["close"].iloc[-1]
    rows = []
    for c in codes:
        pre = float(last[c])
        px = round(pre * (1.0 + price_ratio), 2)
        v = 1e6
        if target is not None and c == target:
            v = target_vol
        if zero is not None and c == zero:
            v = 0.0
        rows.append({"code": c, "name": "票" + c[-2:], "price": px,
                     "pre_close": pre, "volume": v, "amount": v * px})
    return pd.DataFrame(rows, columns=["code", "name", "price", "pre_close",
                                       "volume", "amount"])


def _loose():
    """测试面板只有 30 个工作日、十几只票，把三条规模下限放宽。

    真实常量（MIN_POOL=300 / MIN_BAND=20 / POOL_MIN_AGE=80）由 ConstantTests
    与 test_small_pool_blocks_the_day_before_the_gate 单独守住。
    """
    return patch.multiple(tp, MIN_POOL=1, MIN_BAND=1, POOL_MIN_AGE=10)


def _real_min_pool():
    """只放宽上市天数，仍然使用真实的 MIN_POOL=300，用来验证「池太小」分支。"""
    return patch.multiple(tp, POOL_MIN_AGE=10)


class TradabilityTests(unittest.TestCase):
    def test_zero_volume_stock_never_wins(self):
        panel = _panel()
        # 600000 是成交额最小的一只（必在带内）；零成交时它的量比是 0，
        # 不拦就会排第一。过滤后应由带内下一只接上。
        snap = _snap(panel, zero="600000")
        with _loose():
            dec = tp.select_tail(panel, snap, "2026-12-03")
        codes = [p["code"] for p in dec["picks"]]
        self.assertNotIn("600000", codes)
        self.assertEqual(codes, ["600001"])

    def test_zero_volume_shrinks_the_pool(self):
        panel = _panel()
        snap = _snap(panel, zero="600000")
        with _loose():
            dec = tp.select_tail(panel, snap, "2026-12-03")
        self.assertEqual(dec["pool_size"], 9)

    def test_missing_snapshot_rows_are_not_poolable(self):
        panel = _panel()
        snap = _snap(panel).head(3)
        with _loose():
            dec = tp.select_tail(panel, snap, "2026-12-03")
        self.assertEqual(dec["pool_size"], 3)


class GateTests(unittest.TestCase):
    def test_gate_open_picks_the_shrinking_one(self):
        panel = _panel()
        snap = _snap(panel, target="600000", target_vol=1e5)
        with _loose():
            dec = tp.select_tail(panel, snap, "2026-12-03")
        self.assertTrue(dec["gate_open"])
        self.assertEqual([p["code"] for p in dec["picks"]], ["600000"])
        self.assertLess(dec["picks"][0]["vr20"], 0.2)

    def test_gate_closed_means_no_pick(self):
        panel = _panel()
        # 全市场当日 -9%：T 日净值被砸到 20 日均线以下 → 闸门关闭
        snap = _snap(panel, target="600000", target_vol=1e5, price_ratio=-0.09)
        with _loose():
            dec = tp.select_tail(panel, snap, "2026-12-03")
        self.assertFalse(dec["gate_open"])
        self.assertEqual(dec["picks"], [])
        self.assertIn("闸门关闭", dec["note"])

    def test_small_pool_blocks_the_day_before_the_gate(self):
        panel = _panel()
        snap = _snap(panel).head(3)
        with _real_min_pool():                            # 真实 MIN_POOL=300
            dec = tp.select_tail(panel, snap, "2026-12-03")
        self.assertEqual(dec["picks"], [])
        self.assertIn("池内仅 3 只", dec["note"])


class LimitUpFilterTests(unittest.TestCase):
    def test_near_limit_up_is_excluded_from_pool(self):
        panel = _panel()
        snap = _snap(panel)
        # 把 600000 抬到 +9.8%（> POOL_MAX_ABS_RET1 9.5%）→ 不入池
        snap.loc[snap["code"] == "600000", "price"] = round(
            float(panel["close"].iloc[-1]["600000"]) * 1.098, 2)
        with _loose():
            dec = tp.select_tail(panel, snap, "2026-12-03")
        self.assertEqual(dec["pool_size"], 9)
        self.assertNotIn("600000", [p["code"] for p in dec["picks"]])


class WindowTests(unittest.TestCase):
    def test_date_before_window_returns_error(self):
        panel = _panel()
        dec = tp.select_tail(panel, _snap(panel), "2020-01-02")
        self.assertEqual(dec["error"], "日线窗口不覆盖该日期")
        self.assertEqual(dec["picks"], [])


class RenderTests(unittest.TestCase):
    def _dec(self):
        panel = _panel()
        snap = _snap(panel, target="600000", target_vol=1e5)
        with _loose():
            dec = tp.select_tail(panel, snap, "2026-12-03")
        dec["exit_date"] = "2026-12-04"
        return dec

    def test_card_says_buy_today_sell_next_open(self):
        text = tp.render_markdown(self._dec())
        self.assertIn("14:53", text)
        self.assertIn("14:57", text)
        self.assertIn("09:30 开盘", text)
        self.assertIn("单只满仓", text)
        self.assertIn("2026-12-04", text)

    def test_card_has_no_money_or_position_size(self):
        text = tp.render_markdown(self._dec())
        for bad in ("万元", "$", "股数", "手数", "仓位比例 1/3"):
            self.assertNotIn(bad, text)

    def test_card_has_no_legacy_exit_rules(self):
        text = tp.render_markdown(self._dec())
        for bad in ("+2%", "-2%", "T+3", "止损价", "4 个交易日"):
            self.assertNotIn(bad, text)

    def test_empty_day_card_explains_why_and_has_no_table(self):
        panel = _panel()
        snap = _snap(panel, price_ratio=-0.09)
        with _loose():
            dec = tp.select_tail(panel, snap, "2026-12-03")
        text = tp.render_markdown(dec)
        self.assertIn("今日不出手", text)
        self.assertIn("原因", text)
        self.assertNotIn("| ---", text)

    def test_text_output_names_the_single_stock(self):
        text = tp.render_text(self._dec())
        self.assertIn("600000", text)
        self.assertIn("尾盘选股", text)
        self.assertIn("14:53", text)

    def test_error_branch_renders_without_raising(self):
        panel = _panel()
        dec = tp.select_tail(panel, _snap(panel), "2020-01-02")
        self.assertIn("错误", tp.render_text(dec))
        self.assertIn("未产出", tp.render_markdown(dec))


class ArtifactTests(unittest.TestCase):
    def _dec(self):
        panel = _panel()
        snap = _snap(panel, target="600000", target_vol=1e5)
        with _loose():
            dec = tp.select_tail(panel, snap, "2026-12-03")
        dec["exit_date"] = "2026-12-04"
        return dec

    def test_write_is_idempotent_and_lf(self):
        dec = self._dec()
        with tempfile.TemporaryDirectory() as tmp:
            j1, m1 = tp.write_artifact(dec, tmp)
            j2, m2 = tp.write_artifact(dec, tmp)
            self.assertEqual(j1, j2)
            self.assertEqual(m1, m2)
            self.assertTrue(j1.endswith("2026-12-03.json"))
            self.assertTrue(m1.endswith("2026-12-03.md"))
            with open(m1, "rb") as fh:
                raw = fh.read()
            self.assertNotIn(b"\r\n", raw)
            with open(j1, encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertEqual(data["decision_date"], "2026-12-03")
            self.assertEqual(data["picks"][0]["code"], "600000")
            self.assertIn("generated_at", data)


class ConstantTests(unittest.TestCase):
    def test_single_pick_by_default(self):
        self.assertEqual(tp.TOP_N, 1)

    def test_panel_window_covers_the_pool_min_age(self):
        self.assertGreaterEqual(tp.PANEL_WINDOW, tp.POOL_MIN_AGE + 21)


class VolumeUnitTests(unittest.TestCase):
    """腾讯实时行情的 volume 是混单位的：688 回股、其余回手。

    不归一的话 `vol / vol20`（vol20 来自日线，单位是股）整体差 100 倍，
    跨板块的票不可比 —— 缩量排序正是靠这个数。2026-12-03 的真实快照里
    603656 量比 0.0027，归一后 0.2729。
    """

    def _mix(self, hand="600000", share="688001"):
        rows = []
        for code in (hand, share):
            rows.append({"code": code, "name": "票", "price": 10.0,
                         "pre_close": 10.0, "volume": 1e4, "amount": 1e4 * 10.0})
        return pd.DataFrame(rows)

    def test_hand_volume_is_multiplied_share_is_not(self):
        frame = self._mix()
        frame.loc[frame["code"] == "600000", "volume"] = 1e4       # 手 → k=1
        frame.loc[frame["code"] == "600000", "amount"] = 1e4 * 10.0 * 100.0
        out = tp.normalize_volume(frame)
        by_code = dict(zip(out["code"], out["volume"]))
        self.assertAlmostEqual(by_code["600000"], 1e6)   # 手 ×100 = 股
        self.assertAlmostEqual(by_code["688001"], 1e4)   # 本来就是股，不动

    def test_unjudgeable_rows_keep_their_value(self):
        # 成交额或价格缺失时判定不出单位：宁可不动，也不按猜测乘 100
        frame = pd.DataFrame([
            {"code": "600000", "name": "票", "price": 10.0, "volume": 1e4, "amount": float("nan")},
            {"code": "600001", "name": "票", "price": 0.0, "volume": 1e4, "amount": 1e5},
            {"code": "600002", "name": "票", "price": 10.0, "volume": 0.0, "amount": 0.0},
        ])
        out = tp.normalize_volume(frame)
        self.assertEqual(list(out["volume"]), [1e4, 1e4, 0.0])

    def test_missing_columns_is_a_no_op(self):
        frame = pd.DataFrame([{"code": "600000", "volume": 1e4}])
        out = tp.normalize_volume(frame)
        self.assertNotIn("amount", out.columns)
        self.assertEqual(float(out.loc[0, "volume"]), 1e4)

    def test_normalized_ratio_is_comparable_across_boards(self):
        # 两只经济上完全一样的票（同价、同成交额、同真实成交量）：
        # 主板那只按「手」回（1e5 手 = 1e7 股），科创板按「股」回（1e7 股）。
        # 不归一：0.1 vs 10，差 100 倍；归一后两者都是 10。
        amount = 1e7 * 10.0
        frame = pd.DataFrame([
            {"code": "600000", "name": "票", "price": 10.0, "pre_close": 10.0,
             "volume": 1e5, "amount": amount},
            {"code": "688001", "name": "票", "price": 10.0, "pre_close": 10.0,
             "volume": 1e7, "amount": amount},
        ])
        vol20 = {"600000": 1e6, "688001": 1e6}
        raw = {r.code: r.volume / vol20[r.code] for r in frame.itertuples()}
        out = tp.normalize_volume(frame)
        norm = {r.code: r.volume / vol20[r.code] for r in out.itertuples()}
        self.assertAlmostEqual(raw["600000"] / raw["688001"], 0.01)   # 差 100 倍
        self.assertAlmostEqual(norm["600000"], norm["688001"])        # 归一后一致
        self.assertAlmostEqual(norm["600000"], 10.0)

class HaltTests(unittest.TestCase):
    """验收 3：连续 10 笔跑输基准 → 自动停止推荐。

    熔断必须在**落盘之前**清票：只在卡片上印一行「已熔断」而照样给代码，
    使用者照买，等于没熔断。
    """

    def _dec(self):
        panel = _panel()
        snap = _snap(panel, target="600000", target_vol=1e5)
        with _loose():
            dec = tp.select_tail(panel, snap, "2026-12-03")
        dec["exit_date"] = "2026-12-04"
        return dec

    def _ledger(self, halted=True, streak=10, limit=10):
        reason = ("连续 %d 笔跑输基准（阈值 %d 笔）"
                  % (streak, limit)) if halted else ""
        return {"halted": halted, "halt_streak": streak, "halt_limit": limit,
                "halt_reason": reason, "halt_watch": False, "halt_net_streak": 3,
                "n_trades": 42, "avg_net": -0.004, "cum_net": -0.16,
                "text": "决策 60 天：出票 42／不出手 18"}

    def test_halt_clears_the_pick_and_says_why(self):
        dec = self._dec()
        self.assertTrue(dec["picks"])
        out = tp.apply_halt(dec, self._ledger())
        self.assertEqual(out["picks"], [])
        self.assertTrue(out["halted"])
        self.assertIsNone(out["exit_date"])
        self.assertIn("熔断", out["note"])
        self.assertIn("10", out["note"])
        self.assertIn("跑输基准", out["note"])

    def test_halt_does_not_touch_the_original_decision(self):
        # apply_halt 必须返回新对象：调用方可能还要拿原 dec 做别的判断
        dec = self._dec()
        tp.apply_halt(dec, self._ledger())
        self.assertTrue(dec["picks"])
        self.assertNotIn("halted", dec)

    def test_no_halt_keeps_the_pick(self):
        dec = self._dec()
        out = tp.apply_halt(dec, self._ledger(halted=False, streak=2))
        self.assertTrue(out["picks"])
        self.assertFalse(out.get("halted"))

    def test_halted_card_has_no_stock_and_shows_the_block(self):
        out = tp.apply_halt(self._dec(), self._ledger())
        text = tp.render_markdown(out)
        self.assertIn("已熔断", text)
        self.assertIn("今日不出手", text)
        self.assertNotIn("| 代码", text)          # 没有表格 = 没有票
        self.assertIn("账本", text)

    def test_halted_text_output_has_no_buy_instruction(self):
        out = tp.apply_halt(self._dec(), self._ledger())
        text = tp.render_text(out)
        self.assertIn("熔断", text)
        self.assertNotIn("买入：今天", text)

    def test_halt_reason_is_passed_through_verbatim(self):
        # 熔断理由必须来自账本，不能在卡片上另编一句 —— 窗口口径与连负口径
        # 的措辞完全不同，写死一句话会让使用者看不出是被哪条停掉的。
        out = tp.apply_halt(self._dec(), self._ledger())
        self.assertIn("跑输基准", tp.render_markdown(out))
        led = self._ledger()
        led["halt_reason"] = "最近 20 笔平均跑输基准 0.15 个百分点（下限 0.10）"
        out = tp.apply_halt(self._dec(), led)
        self.assertIn("最近 20 笔平均跑输基准 0.15", out["note"])
        self.assertIn("最近 20 笔平均跑输基准 0.15", tp.render_markdown(out))
        # 处置句由卡片补，且只出现一次
        self.assertEqual(out["note"].count("已熔断"), 1)
        self.assertIn("等人工复核", out["note"])


class DeadlineTests(unittest.TestCase):
    """产品定义第六条验收 ①：14:53 前必须有结论。

    晚于 deadline 出结果比不出更坏 —— 卡片还写着「今天 14:53–14:57 买入」，
    而那个窗口已经过去，追进去的成交价与回测口径无关。所以要在卡片上明说放弃。
    """

    def _dec(self, picks=True):
        panel = _panel()
        snap = _snap(panel, target="600000", target_vol=1e5)
        with _loose():
            dec = tp.select_tail(panel, snap, "2026-12-03")
        dec["exit_date"] = "2026-12-04"
        if not picks:
            dec["picks"] = []
            dec["note"] = "择时闸门关闭，今日不出手"
        return dec

    def _now(self, hh, mm, ss=0):
        import datetime as _dt
        return _dt.datetime(2026, 12, 3, hh, mm, ss)

    def test_before_deadline_is_not_late(self):
        dec = self._dec()
        with patch.object(tp, "beijing_now", lambda: self._now(14, 52, 30)):
            self.assertIsNone(tp._deadline_missed(dec))

    def test_after_deadline_is_late_and_says_do_not_buy(self):
        dec = self._dec()
        with patch.object(tp, "beijing_now", lambda: self._now(14, 55, 7)):
            msg = tp._deadline_missed(dec)
        self.assertIsNotNone(msg)
        self.assertIn("14:53:00", msg)
        self.assertIn("不要买", msg)

    def test_cash_day_is_never_late(self):
        # 空仓结论晚一点不伤害任何人，不该给「今日不出手」也挂一条超时
        dec = self._dec(picks=False)
        with patch.object(tp, "beijing_now", lambda: self._now(15, 30)):
            self.assertIsNone(tp._deadline_missed(dec))

    def test_replay_is_never_late(self):
        # 回放用历史快照，拿现在的时间比 deadline 等于每次必判超时
        dec = self._dec()
        dec["replay"] = True
        with patch.object(tp, "beijing_now", lambda: self._now(22, 0)):
            self.assertIsNone(tp._deadline_missed(dec))

    def test_card_says_do_not_buy_when_late(self):
        # 超时卡片绝不能还教人「今天 14:53–14:57 买入」：窗口已经过去了
        dec = self._dec()
        dec["deadline_missed"] = "决策完成于 14:55:07，已晚于 14:53:00 的硬 deadline。"
        text = tp.render_markdown(dec)
        self.assertIn("今天不要买", text)
        self.assertIn("今天不买入", text)
        self.assertNotIn("手动买入这一只", text)
        self.assertNotIn("09:30 开盘**手动卖出", text)

    def test_text_output_marks_the_deadline(self):
        dec = self._dec()
        dec["deadline_missed"] = "决策完成于 14:55:07"
        text = tp.render_text(dec)
        self.assertIn("超时", text)
        self.assertIn("14:55:07", text)

    def test_deadline_constant_matches_the_product_definition(self):
        # 产品定义：14:53 前出结论，14:53–14:57 买入
        self.assertEqual(tp.DECISION_DEADLINE_HHMMSS, 145300)


class RankKeyTests(unittest.TestCase):
    """排序键：带内加权分数最高（生产口径）vs 带内量比最小（旧口径）。

    2026-12-07 在同一低流动性带、同一批可成交样本、同样扣 0.3115% 往返成本上
    做过正面对撞：量比最小 top1 超额 -0.0734%/日（t=-1.26），加权分数最高
    +0.1382%/日（t=+4.78）。负 alpha 出在排序键上，所以这里守两件事：
    默认用哪个键，以及算不出分数时怎么办（抛 / 出带，绝不静默回填）。
    """

    @staticmethod
    def _wide_band():
        """把带放宽到 25%，让成交额最小的两只都落进带内。"""
        return patch.object(tp, "BAND_PCT", 0.25)

    def _scores(self):
        return pd.Series({"600000": 10.0, "600001": 90.0})

    def test_default_key_is_the_weighted_score(self):
        self.assertEqual(tp.RANK_BY, "score")
        self.assertEqual(set(tp.RANK_KEYS), {"vr", "score"})

    def test_factor_keys_exclude_what_1450_cannot_see(self):
        # 热点/龙虎榜/资金流都是盘后快照，14:50 拿不到。留着它们等于让一个
        # 恒为 NaN 的因子占着 0.57 的权重，剩余因子反而被压扁。
        for key in ("hot_theme", "dragon_tiger", "capital_flow"):
            self.assertNotIn(key, tp.FACTOR_KEYS)
        self.assertIn("liq_dev", tp.FACTOR_KEYS)

    def test_score_key_picks_the_highest_scored_name(self):
        panel = _panel()
        snap = _snap(panel)
        with self._wide_band(), _loose():
            by_vr = tp.select_tail(panel, snap, "2026-12-03")
            by_score = tp.select_tail(panel, snap, "2026-12-03",
                                      scores=self._scores(), rank_by="score")
        # 同一带、同一只快照：量比全打平后按代码取第一只，分数键取分数最高那只
        self.assertEqual([p["code"] for p in by_vr["picks"]], ["600000"])
        self.assertEqual([p["code"] for p in by_score["picks"]], ["600001"])
        self.assertEqual(by_vr["rank_by"], "vr")
        self.assertEqual(by_score["rank_by"], "score")
        self.assertAlmostEqual(by_score["picks"][0]["score"], 90.0)
        self.assertIsNone(by_vr["picks"][0]["score"])

    def test_missing_scores_raise_instead_of_ranking_on_nothing(self):
        panel = _panel()
        with _loose():
            with self.assertRaises(ValueError):
                tp.select_tail(panel, _snap(panel), "2026-12-03", rank_by="score")

    def test_names_without_a_score_drop_out_of_the_band(self):
        panel = _panel()
        scores = pd.Series({"600000": 50.0})        # 只有一只算得出分数
        with self._wide_band(), _loose():
            dec = tp.select_tail(panel, _snap(panel), "2026-12-03",
                                 scores=scores, rank_by="score")
        self.assertEqual(dec["band_size"], 1)
        self.assertEqual([p["code"] for p in dec["picks"]], ["600000"])

    def test_card_shows_the_score_instead_of_the_volume_ratio(self):
        panel = _panel()
        with self._wide_band(), _loose():
            dec = tp.select_tail(panel, _snap(panel), "2026-12-03",
                                 scores=self._scores(), rank_by="score")
        dec["exit_date"] = "2026-12-04"
        md = tp.render_markdown(dec)
        self.assertIn("加权分数", md)
        self.assertIn("| 90.0 |", md)
        self.assertNotIn("量比", md)
        self.assertIn("加权分数 90.0", tp.render_text(dec))

    def test_vr_card_still_shows_the_volume_ratio(self):
        panel = _panel()
        snap = _snap(panel, target="600000", target_vol=1e5)
        with _loose():
            dec = tp.select_tail(panel, snap, "2026-12-03")
        dec["exit_date"] = "2026-12-04"
        self.assertNotIn("加权分数", tp.render_markdown(dec))
        self.assertIn("量比", tp.render_text(dec))

    def test_factor_scores_refuses_a_panel_without_history(self):
        with self.assertRaises(RuntimeError) as ctx:
            tp.factor_scores(_panel(), "2026-12-03")
        self.assertIn("long", str(ctx.exception))

    def test_factor_scores_is_empty_when_nothing_precedes_the_day(self):
        panel = _panel()
        idx = panel["close"].index
        panel["long"] = pd.DataFrame([
            {"code": c, "date": idx[-1], "open": 10.0, "high": 10.0, "low": 10.0,
             "close": 10.0, "volume": 1e6, "amount": 1e8}
            for c in panel["close"].columns])
        self.assertEqual(len(tp.factor_scores(panel, "2026-12-03")), 0)


if __name__ == "__main__":
    unittest.main()