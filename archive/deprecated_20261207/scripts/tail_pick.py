# -*- coding: utf-8 -*-
"""尾盘单票选股（14:50 决策，T 日尾盘买，T+1 开盘卖）。

口径见 docs/产品定义_20261206.md：
  · 决策时点：T 日 14:45–14:53，数据 = T-1 及更早日线 + T 日 14:50 实时快照；
  · 输出：**1 只**（名次衰减实测 rank2/rank3 净收益接近零或为负）；
  · 买入：T 日 14:53–14:57 手动；卖出：T+1 09:30 开盘手动；
  · 不设止盈、不设常规止损，持有期只有一个隔夜。

为什么另起一条入口而不是复用 strategies/short_term.py：
  那条链路 2026-12-04 实测 685.6 秒（其中约 470 秒是东方财富日线逐只超时重试），
  物理上跨过 15:00 收盘；本入口只用本地日线缓存 + 一次全市场行情快照，
  全程不发逐只请求，预算 60 秒内。

用法：
  python scripts/tail_pick.py                     # 实盘：现在取快照并出票
  python scripts/tail_pick.py --replay 2026-12-03T14:50:38.057424
                                                  # 回放：用库里已有的真实快照
  python scripts/tail_pick.py --dry-run           # 只打印，不落盘
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

import numpy as np
import pandas as pd

from core.trading_calendar import (beijing_now, is_trading_day_readonly,
                                   next_trading_day)

__all__ = [
    "TAIL_PICKS_DIR", "PANEL_WINDOW", "TOP_N",
    "VOLUME_HAND_MIN_RATIO", "normalize_volume",
    "POOL_MIN_AGE", "POOL_MIN_AMT20", "POOL_MIN_PX", "POOL_MAX_ABS_RET1",
    "BAND_PCT", "MIN_POOL", "MIN_BAND", "KLINE_DB", "V5_DB", "INTRADAY_DB",
    "RANK_BY", "RANK_KEYS", "FACTOR_KEYS", "factor_scores",
    "load_live_panel", "snapshot_from_db", "snapshot_live",
    "select_tail", "render_text", "render_markdown", "write_artifact",
]

# 第 1/2 层阈值（2026-12-06 从 portfolio/daily_picks.py 迁入：那一套是「盘后完整日线
# → T+1 开盘买 → 持 4 日」的并行策略，已整体下线；尾盘单票是唯一生产实现，阈值跟着它走）
POOL_MIN_AGE = 80            # 上市 >= 80 个交易日
POOL_MIN_AMT20 = 5e7         # 20 日均额 >= 5000 万
POOL_MIN_PX = 2.0            # 股价 > 2 元
POOL_MAX_ABS_RET1 = 0.095    # |当日涨跌| < 9.5%（涨停买不到）
BAND_PCT = 0.15              # 低流动性带 = 池内 amt20 横截面分位 < 15%
MIN_POOL = 300               # 池内不足 300 只说明截面残了，当天不出手
MIN_BAND = 20                # 带内不足 20 只同样不出手

KLINE_DB = 'data/cache/kline_cache.db'
# v5 快照库：写入方是 scripts/prewarm_v5_kline.py 与 core/data_engine.py，两边都指这一份。
# 旧库 v5_kline_cache.db 停在 2026-12-04 且再没人写，读它等于读死档。
V5_DB = 'data/cache/v5_kline_factor_cache.db'
INTRADAY_DB = 'data/cache/intraday_quotes_v5.db'

# 单票。这条规则的全部胜负都压在「排序键」上：
#   2026-12-07 在**同一低流动性带、同一批可成交样本、同样扣 0.3115% 往返成本**上
#   做过正面对撞（core/tail_acceptance_v5.py，池条件与本文件 POOL_* 逐项一致）：
#     带内量比最小 top1   超额 -0.0734%/日（t=-1.26），相对带内等权 -0.1839%（t=-3.21）
#     带内加权分数最高    超额 +0.1382%/日（t=+4.78），相对带内等权 +0.0277%（t=+0.99）
#   「带内选票」这个动作本身是中性的，负 alpha 全出在「量比最小」这个排序键上。
#   旧的「rank1 净 +0.72%/笔」出自未剔一字板、分位算在全宇宙的样本，已作废。
TOP_N = 1

# 生产排序键：带内加权分数最高。因子只用 T-1 及更早的日线（14:50 决策时 T 日还没
# 收盘）。实测滞后一根只让超额从 +0.1601% 掉到 +0.1382%、第一名 45.7% 重合——
# 不需要盘中因子也能拿到这份 alpha。
RANK_BY = "score"
RANK_KEYS = ("vr", "score")

# 加权分数只用这 7 个能从日线自算的因子。热点/龙虎榜/资金流三个快照类因子在
# 14:50 拿不到，生产权重里它们合计也只占 0.57，剔掉后按剩余权重重归一。
FACTOR_KEYS = ("liq_dev", "reversal_20d", "vol_dev", "volatility",
               "momentum", "technical", "volume_price")

# 决策硬 deadline：产品定义要求 14:53 前把结论交到手上，留 4 分钟给人下单。
# 超过这个点才出结果，卡片上的「今天 14:53–14:57 买入」就是一句空话 —— 与其让
# 人追高买入，不如明确说今天放弃。实测正常路径 9.7~17.0 秒，触发这条说明行情
# 接口抽风或面板读到了异常慢的盘，那不是今天该出手的一天。
DECISION_DEADLINE_HHMMSS = 145300

# 面板窗口：120 个交易日足够算 age>=80、20 日均额与 20 日净值均线，
# 实测读数 15.8 秒（全历史 32 秒）。闸门布尔结论与全量面板 0 差异（100/100 天）。
PANEL_WINDOW = 120

TAIL_PICKS_DIR = os.path.join(PROJECT_ROOT, "data", "run_state", "tail")

# 腾讯实时行情的 volume 是混单位的：688（科创板）回「股」，其余板块回「手」。
# 判定办法是用成交额反推 k = amount / (volume * price)：
#   股 → k≈1（实测 1.01~1.05，因为 amount 是万元四舍五入再乘回来的）
#   手 → k≈100（实测 102~106）
# 2026-12-03 与 2026-12-04 两次全市场快照各 5200 行，k 只落在这两个区间，0% 落空。
VOLUME_HAND_MIN_RATIO = 10.0


def normalize_volume(frame):
    """把混单位的成交量统一成「股」。

    不归一时 `vol / vol20` 会整体差 100 倍，跨板块的票根本不可比：2026-12-03 的
    真实快照里 603656 量比 0.0027，归一后 0.2729 —— 同一个数差两个数量级，而
    缩量排序正是靠这个数。

    判定不出来的行（amount/price 缺失或非正、volume 为 0）**保持原值**：宁可少
    换算一格，也不要按猜测乘 100 把停牌或空票的量放大出来。
    """
    out = frame.copy()
    if out.empty or not {"volume", "amount", "price"} <= set(out.columns):
        return out
    volume = pd.to_numeric(out["volume"], errors="coerce")
    amount = pd.to_numeric(out["amount"], errors="coerce")
    price = pd.to_numeric(out["price"], errors="coerce")
    ok = (volume > 0) & (amount > 0) & (price > 0)
    hand = ok & ((amount / (volume * price)) >= VOLUME_HAND_MIN_RATIO)
    if bool(hand.any()):
        out.loc[hand, "volume"] = volume.loc[hand] * 100.0
    return out


# ---------------------------------------------------------------------------
# 面板：只读最近 N 个交易日，两个日线源合并去重（同一 (code,date) 优先保留成交额有效行）
# ---------------------------------------------------------------------------
def _slim_frame(db_path, v5_path, start):
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        k = pd.read_sql(
            "SELECT code, date, open, high, low, close, volume, amount "
            "FROM kline_cache WHERE date >= ?", con, params=(start,))
    finally:
        con.close()
    frames = [k]
    if v5_path:
        try:
            con = sqlite3.connect(f"file:{v5_path}?mode=ro", uri=True)
            try:
                frames.append(pd.read_sql(
                    """SELECT s.code AS code, b.date AS date, b.open AS open,
                              b.high AS high, b.low AS low, b.close AS close,
                              b.volume AS volume, b.amount AS amount
                       FROM kline_bars_v5 b
                       JOIN kline_snapshots_v5 s ON s.snapshot_id = b.snapshot_id
                       WHERE s.adjustment = 'none' AND s.volume_unit = 'shares'
                         AND s.amount_unit = 'CNY' AND b.date >= ?""",
                    con, params=(start,)))
            finally:
                con.close()
        except Exception as exc:
            print(f"[warn] 跳过 v5 数据源：{exc}", flush=True)
    df = pd.concat(frames, ignore_index=True)
    df["code"] = df["code"].astype(str).str.zfill(6)
    df["date"] = pd.to_datetime(df["date"])
    for col in ("open", "high", "low", "close", "volume", "amount"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df[df["close"].notna() & (df["close"] > 0)]
    # 同 (code, date) 两个源都有时优先保留成交额有效的那一行（与生产同规则）
    df["_amt_ok"] = (df["amount"].fillna(0) > 0).astype(int)
    df = df.sort_values(["code", "date", "_amt_ok"],
                        ascending=[True, True, False])
    return df.drop_duplicates(subset=["code", "date"], keep="first")


def load_live_panel(db_path=KLINE_DB, v5_path=V5_DB, window=PANEL_WINDOW):
    """返回 (面板 dict, 窗口起始日)。

    面板字段 = close/vol/amt/ret1/amt20/vol20/age/mkt/ma20 + long（日线长表）。
    long 一起带出来是为了算因子时不必二次读库：读一遍 kline_cache 实测 14~29 秒，
    在 14:50 那条预算里省掉它比什么都值。
    """
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT MIN(date) FROM (SELECT DISTINCT date FROM kline_cache "
            "ORDER BY date DESC LIMIT ?)", (int(window),)).fetchone()
    finally:
        con.close()
    if not row or not row[0]:
        raise RuntimeError("日线库为空，无法建面板")
    start = row[0]
    df = _slim_frame(db_path, v5_path, start)
    close = df.pivot(index="date", columns="code", values="close").sort_index()
    if len(close.index) < 21:
        raise RuntimeError(f"日线窗口只有 {len(close.index)} 个交易日，不足以算 20 日均线")
    vol = df.pivot(index="date", columns="code", values="volume").sort_index()
    amt = df.pivot(index="date", columns="code", values="amount").sort_index()
    ret1 = close.pct_change()
    mkt = (1 + ret1.mean(axis=1).fillna(0)).cumprod()
    return {
        "close": close, "vol": vol, "amt": amt, "ret1": ret1,
        "amt20": amt.rolling(20, min_periods=10).mean(),
        "vol20": vol.rolling(20, min_periods=10).mean(),
        "age": close.notna().cumsum(),
        "mkt": mkt, "ma20": mkt.rolling(20).mean(),
        "long": df,
    }, start


def factor_scores(panel, day, *, keys=FACTOR_KEYS):
    """决策日可用的加权分数（index=code），只用**严格早于 day** 的日线。

    为什么不是「整张面板算完再 shift(1)」：14:50 时 T 日的收盘价根本不存在，直接
    把样本截到 T-1 比「先算再后移」少一个隐含假设。实测两种口径在 2026-12-03 的
    5203 只票上 corr=0.999999、第一名一致。

    算不出来的票返回 NaN，由 select_tail 剔除——绝不回填常数。
    """
    long_df = panel.get("long")
    if long_df is None or len(long_df) == 0:
        raise RuntimeError("面板缺少日线长表（long），无法计算因子分数")
    cut = np.datetime64(str(day)[:10])
    hist = long_df[long_df["date"].to_numpy() < cut].copy()
    if hist.empty:
        return pd.Series(dtype="float64")

    from core.hold4_acceptance_v5 import score_panel
    from core.oos_validator import OOSValidator
    from core.scoring_model import ScoringModel

    work = OOSValidator.adjust_price_breaks(hist)
    validator = OOSValidator(project_root=PROJECT_ROOT)
    validator._compute_kline_factors(work, list(keys))
    weights = ScoringModel().get_weights("short")
    work = work.assign(_score=np.asarray(score_panel(work, weights, keys),
                                         dtype="float64"))
    last = work[work["date"] == work["date"].max()]
    out = pd.Series(last["_score"].to_numpy(dtype="float64"),
                    index=last["code"].astype(str).to_numpy())
    return out[~out.index.duplicated(keep="first")]


# ---------------------------------------------------------------------------
# 快照：实盘一次全市场行情；回放读库里已存的真实快照
# ---------------------------------------------------------------------------
_SNAP_COLUMNS = ["code", "name", "price", "pre_close", "volume", "amount"]


def snapshot_from_db(path=INTRADAY_DB, received_at=None):
    """读一条已落库的真实快照。received_at 为空取库里最新一条。"""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        if received_at is None:
            row = con.execute(
                "SELECT received_at FROM intraday_snapshots_v5 "
                "ORDER BY received_at DESC LIMIT 1").fetchone()
            if not row:
                raise RuntimeError("库里没有任何快照")
            received_at = row[0]
        else:
            row = con.execute(
                "SELECT received_at FROM intraday_snapshots_v5 WHERE received_at = ?",
                (received_at,)).fetchone()
            if not row:
                raise RuntimeError(f"快照不存在：{received_at}")
        unit_row = con.execute(
            "SELECT volume_unit FROM intraday_snapshots_v5 WHERE received_at = ?",
            (received_at,)).fetchone()
        volume_unit = unit_row[0] if unit_row else None
        rows = con.execute(
            "SELECT code, name, price, pre_close, volume, amount "
            "FROM intraday_quotes_v5 WHERE received_at = ?",
            (received_at,)).fetchall()
    finally:
        con.close()
    if not rows:
        raise RuntimeError(f"快照无行情行：{received_at}")
    df = pd.DataFrame(rows, columns=_SNAP_COLUMNS)
    df["code"] = df["code"].astype(str).str.zfill(6)
    df = df.drop_duplicates(subset=["code"], keep="first")
    # 2026-12-06 之前落库的快照 volume_unit 一律 source_native_unknown（手股混写），
    # 读路径必须自己归一；已经标了 shares 的是归一后的，再乘一次就翻 100 倍。
    if volume_unit != "shares":
        df = normalize_volume(df)
        df.attrs["volume_unit"] = "shares"
    else:
        df.attrs["volume_unit"] = volume_unit
    return df, received_at


def snapshot_live(universe_db=None, saver=None):
    """取一次全市场实时行情（腾讯，约 8 秒）。只在交易日连续竞价时段允许。

    `saver` 为空时不落库（回放、测试与 --dry-run 都走这条）。生产路径由 main()
    传 `_snapshot_saver`：尾盘单票的判断依据必须留痕，否则 intraday_oos_panel_v5
    与 tail_shadow_audit_v5 这些审计模块拿不到「当时看到了什么价」，
    产品定义第五节「模型算法依据数据自我迭代」从第一步就是断的。
    """
    from core.ashare_session import continuous_session_end
    from core.data_engine import DataEngine, close_thread_conns

    now = beijing_now()
    if is_trading_day_readonly(now.date()) is not True:
        raise RuntimeError("今日不是交易日，尾盘选股不运行")
    deadline = continuous_session_end(now)
    if deadline is None:
        raise RuntimeError("现在不在连续竞价时段（9:30–11:30 / 13:00–14:57）")
    try:
        engine = DataEngine(initialize_legacy=False)
        if universe_db:
            from core.v5_universe_cache import read_universe
            universe = read_universe(universe_db, as_of=now)
            if universe:
                engine._all_codes = universe["codes"]
        frame = engine.get_all_quotes()
    finally:
        close_thread_conns()
    if frame is None or frame.empty:
        raise RuntimeError("行情快照为空")
    received = beijing_now()
    if received >= deadline:
        raise RuntimeError("行情采集完成时已超过连续竞价窗口")
    if saver is not None:
        # 落库是旁路：失败只记一笔，绝不挡住当天出票（不可成交才是真事故）
        try:
            saver(frame, received)
        except Exception as exc:  # noqa: BLE001 - 旁路记录不得影响交付
            print("[快照] 落库失败（不影响选股）：%s" % exc, flush=True)
    df = frame[[c for c in _SNAP_COLUMNS if c in frame.columns]].copy()
    df["code"] = df["code"].astype(str).str.zfill(6)
    df = normalize_volume(df)
    df.attrs["volume_unit"] = "shares"
    return df.drop_duplicates(subset=["code"], keep="first"), received.isoformat()


# ---------------------------------------------------------------------------
# 决策：闸门 → 池 → 低流动性带 → 带内排序（分数最高 / 量比最小）→ 取 1 只
# ---------------------------------------------------------------------------
def _panel_pos(panel, day):
    """返回「严格早于 day 的最后一个交易日」下标；day 早于窗口时返回 None。"""
    dates = [str(x)[:10] for x in panel["close"].index]
    pos = int(np.searchsorted(np.array(dates), str(day)[:10], side="left")) - 1
    return pos if pos >= 20 else None


def select_tail(panel, snap, day, *, top_n=TOP_N, snapshot_at=None,
                scores=None, rank_by="vr"):
    """在 T 日 14:50 的快照上做单票决策。返回决策 dict（不含 IO）。

    rank_by="vr"    → 带内量比最小（旧口径，留着对账与回退）
    rank_by="score" → 带内加权分数最高（生产口径，scores 由 factor_scores() 给）
    scores 缺省 None 时只有 "vr" 可用——绝不回填常数把「没有因子」伪装成中性。
    """
    pos = _panel_pos(panel, day)
    if pos is None:
        return {"decision_date": str(day)[:10], "error": "日线窗口不覆盖该日期",
                "gate_open": None, "picks": []}
    amt20 = panel["amt20"].iloc[pos]
    vol20 = panel["vol20"].iloc[pos]
    age = panel["age"].iloc[pos]

    snap = snap.copy()
    snap["code"] = snap["code"].astype(str).str.zfill(6)
    snap = snap.drop_duplicates(subset=["code"], keep="first").set_index("code")
    s = snap.reindex(amt20.index)
    price = pd.to_numeric(s["price"], errors="coerce")
    pre = pd.to_numeric(s["pre_close"], errors="coerce")
    vol = pd.to_numeric(s["volume"], errors="coerce")
    amt = pd.to_numeric(s["amount"], errors="coerce")
    with np.errstate(invalid="ignore", divide="ignore"):
        ret1 = price / pre - 1.0
    # 可交易过滤：当日零成交（停牌/未开盘/数据缺）一律不许进池，
    # 否则 vr20 = 0 会把一只根本没成交的票排到第一名。
    tradable = (vol > 0) & (amt > 0) & price.notna() & (price > 0) & pre.notna()
    ok = ((age >= POOL_MIN_AGE) & (amt20 >= POOL_MIN_AMT20) & (price > POOL_MIN_PX)
          & (ret1.abs() < POOL_MAX_ABS_RET1)) & tradable
    ok = ok.fillna(False).astype(bool)
    n_pool = int(ok.sum())

    # 择时闸门：历史净值只取到 T-1，T 日净值按快照的截面等权收益推进。
    # 这样既不使用收盘后才知道的当天日线，也与全量面板口径一致（100/100 天同结论）。
    mkt_hist = panel["mkt"].iloc[:pos + 1]
    day_ret = float(pd.Series(ret1[tradable.fillna(False).astype(bool)]).mean()) \
        if bool(tradable.fillna(False).any()) else 0.0
    if not np.isfinite(day_ret):
        day_ret = 0.0
    mkt_today = float(mkt_hist.iloc[-1]) * (1.0 + day_ret)
    series = pd.concat([mkt_hist, pd.Series([mkt_today])], ignore_index=True)
    ma20_today = float(series.rolling(20).mean().iloc[-1])
    gate_open = bool(mkt_today > ma20_today) if np.isfinite(ma20_today) else None

    dec = {
        "version": 1,
        "decision_date": str(day)[:10],
        "snapshot_at": snapshot_at,
        "gate_open": gate_open,
        "gate_mkt": round(mkt_today, 4),
        "gate_ma20": round(ma20_today, 4) if np.isfinite(ma20_today) else None,
        "pool_size": n_pool,
        "band_size": 0,
        "rank_by": rank_by,
        "note": "",
        "top_n": top_n,
        "picks": [],
    }
    if n_pool < MIN_POOL:
        dec["note"] = f"池内仅 {n_pool} 只（<{MIN_POOL}），行情不完整，今日不出手"
        return dec
    if not gate_open:
        dec["note"] = "择时闸门关闭，今日不出手"
        return dec

    vr = (vol / vol20).where(ok)
    pct = amt20.where(ok).rank(pct=True)
    band = ok & (pct < BAND_PCT)

    score = None
    if rank_by == "score":
        if scores is None:
            raise ValueError("rank_by=score 需要传入 scores（先用 factor_scores 算）")
        score = pd.Series(np.asarray(scores, dtype="float64"),
                          index=pd.Index([str(x) for x in np.asarray(scores.index)]))
        score = score[~score.index.duplicated(keep="first")].reindex(vr.index)
        band = band & np.isfinite(score.to_numpy(dtype="float64"))
    else:
        band = band & np.isfinite(vr)
    n_band = int(band.sum())
    dec["band_size"] = n_band
    if n_band < MIN_BAND:
        dec["note"] = f"低流动性带内仅 {n_band} 只（<{MIN_BAND}），今日不出手"
        return dec

    cand = pd.DataFrame({
        "code": vr.index[band],
        "vr20": vr[band].values,
        "amt20": amt20[band].values,
        "amt20_pct": pct[band].values,
        "price": price[band].values,
        "ret1": ret1[band].values,
        "amt": amt[band].values,
        "score": (score[band].values if score is not None
                  else np.full(n_band, np.nan)),
        "name": s["name"][band].fillna("").astype(str).values,
    })
    if rank_by == "score":
        cand = cand.sort_values(["score", "code"], ascending=[False, True])
        dec["note"] = f"带内 {n_band} 只，加权分数最高 1 只"
    else:
        cand = cand.sort_values(["vr20", "code"], ascending=[True, True])
        dec["note"] = f"带内 {n_band} 只，缩量最极端 1 只"
    cand = cand.head(int(top_n)).reset_index(drop=True)
    dec["picks"] = [{
        "code": str(r.code),
        "name": str(r["name"]),
        "rank": int(i) + 1,
        "price": round(float(r.price), 2),
        "ret1": round(float(r.ret1), 4),
        "vr20": round(float(r.vr20), 4),
        "score": round(float(r.score), 2) if np.isfinite(r.score) else None,
        "amt20_yi": round(float(r.amt20) / 1e8, 3),
        "amt20_pct": round(float(r.amt20_pct), 4),
        "amt_yi": round(float(r.amt) / 1e8, 4),
    } for i, r in cand.iterrows()]
    return dec


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------
def _ledger_summary(path=None):
    """账本现状：让使用者一眼看到这套东西最近灵不灵，而不是只看到今天的票。

    账本读不出来绝不阻断出票：账本是复盘工具，不是决策的前置条件。
    """
    try:
        from scripts.tail_ledger import format_summary, load_ledger, summarize
    except Exception:
        try:
            from tail_ledger import format_summary, load_ledger, summarize
        except Exception:
            return None
    try:
        records = load_ledger() if path is None else load_ledger(path)
        s = summarize(records)
    except Exception:
        return None
    lines = format_summary(s).split(chr(10))[2:]   # 去掉标题与分隔线
    halt = s.get("halt") or {}
    return {
        "halted": bool(halt.get("halted")),
        "halt_streak": halt.get("streak"),
        "halt_limit": halt.get("limit"),
        "halt_reason": halt.get("reason") or "",
        "halt_watch": bool(halt.get("watch")),
        "halt_net_streak": halt.get("net_streak"),
        "n_trades": s.get("n_trades"),
        "avg_net": s.get("avg_net"),
        "cum_net": s.get("cum_net"),
        "text": chr(10).join(lines),
    }


def _ledger_block(dec):
    """终端版账本块：一行标题 + 缩进后的摘要。没有账本就什么都不加。"""
    led = dec.get("ledger") or {}
    if not led.get("text"):
        return ""
    return chr(10) + "账本：" + led["text"].replace(chr(10), chr(10) + "  ")


def _ledger_lines(dec):
    """卡片版账本块：引用块若干行，放在「怎么做」之前。"""
    led = dec.get("ledger") or {}
    out = []
    if led.get("halted"):
        out.append("**已熔断**：%s → 今日不推荐。" % _halt_why(led))
        out.append("")
    if led.get("text"):
        out.append("**账本**")
        out.append("")
        for one in led["text"].split(chr(10)):
            out.append("> " + one)
        out.append("")
    return out


def render_text(dec):
    out = ["===== %s 尾盘选股 =====" % dec.get("decision_date", "")]
    if dec.get("error"):
        out.append("错误：%s" % dec["error"])
        return chr(10).join(out)
    gate = dec.get("gate_open")
    gate_txt = "开启" if gate else ("关闭" if gate is False else "未知")
    out.append("择时闸门：%s（全池净值 %s ／ MA20 %s）" % (
        gate_txt, dec.get("gate_mkt"), dec.get("gate_ma20")))
    out.append("池 %s 只 ／ 带内 %s 只" % (dec.get("pool_size"), dec.get("band_size")))
    led = dec.get("ledger") or {}
    led_block = _ledger_block(dec)
    if led.get("halted"):
        out.append("**已熔断：%s → 今日不推荐**" % _halt_why(led))
    if not dec.get("picks"):
        out.append("**今日不出手。**")
        if not led.get("halted"):        # 熔断时上面那行已经是原因了
            out.append("原因：%s" % dec.get("note"))
        if led_block:
            out.append(led_block)
        return chr(10).join(out)
    p = dec["picks"][0]
    out.append("**%s %s**" % (p["code"], p["name"]))
    if p.get("score") is not None:
        out.append("14:50 参考价 %.2f ／ 当日 %+.2f%% ／ 加权分数 %.1f ／ 20 日均额 %.3f 亿" % (
            p["price"], p["ret1"] * 100, p["score"], p["amt20_yi"]))
    else:
        out.append("14:50 参考价 %.2f ／ 当日 %+.2f%% ／ 量比 %.4f ／ 20 日均额 %.3f 亿" % (
            p["price"], p["ret1"] * 100, p["vr20"], p["amt20_yi"]))
    out.append("买入：今天 14:53–14:57 手动 ／ 卖出：%s 09:30 开盘手动" % (
        dec.get("exit_date") or "下一交易日"))
    out.append("仓位：单只满仓（不加仓、不摊平）")
    if dec.get("deadline_missed"):
        out.append("**超时：%s**" % dec["deadline_missed"])
    if led_block:
        out.append(led_block)
    return chr(10).join(out)


def render_markdown(dec):
    d = dec.get("decision_date", "")
    lines = ["# %s 尾盘选股" % d, ""]
    if dec.get("error"):
        lines.append("**未产出：%s**" % dec["error"])
        return chr(10).join(lines) + chr(10)
    gate = dec.get("gate_open")
    if gate:
        lines.append("**择时闸门：开启**（全池净值 %s ≥ MA20 %s）" % (
            dec.get("gate_mkt"), dec.get("gate_ma20")))
    else:
        lines.append("**择时闸门：关闭**（全池净值 %s ＜ MA20 %s）" % (
            dec.get("gate_mkt"), dec.get("gate_ma20")))
    lines.append("")
    lines.extend(_ledger_lines(dec))
    if not dec.get("picks"):
        lines.append("**今日不出手，不买入。**")
        lines.append("")
        if not (dec.get("ledger") or {}).get("halted"):   # 熔断时上面已写原因
            lines.append("> 原因：%s" % (dec.get("note") or "-"))
            lines.append(">")
        lines.append("> 下一交易日 14:50 重新评估。")
        return chr(10).join(lines) + chr(10)
    p = dec["picks"][0]
    if p.get("score") is not None:
        lines.append("| 代码 | 名称 | 14:50 参考价 | 当日涨跌 | 加权分数 | 20 日均额(亿) |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        lines.append("| %s | %s | %.2f | %+.2f%% | %.1f | %.3f |" % (
            p["code"], p["name"], p["price"], p["ret1"] * 100,
            p["score"], p["amt20_yi"]))
    else:
        lines.append("| 代码 | 名称 | 14:50 参考价 | 当日涨跌 | 量比 | 20 日均额(亿) |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        lines.append("| %s | %s | %.2f | %+.2f%% | %.4f | %.3f |" % (
            p["code"], p["name"], p["price"], p["ret1"] * 100,
            p["vr20"], p["amt20_yi"]))
    lines.append("**怎么做**")
    lines.append("")
    if dec.get("deadline_missed"):
        # 超时就不给买入指令：14:53–14:57 那个窗口已经过去了，还教人去买
        # 等于把回测口径套到一个买不进的价上。
        lines.append("> **今天不要买。** %s" % dec["deadline_missed"])
        lines.append("")
        lines.append("1. 今天不买入 —— 决策窗口已过；下一交易日 14:50 重新评估。")
        lines.append("")
        lines.append("> 下单与成交由使用者自行完成；本卡片只给方向、仓位比例与卖出时点。")
        return chr(10).join(lines) + chr(10)
    lines.append("1. 今天 **14:53–14:57** 手动买入这一只，仓位单只满仓；"
                 "买不到（涨停/停牌）就当日空仓，不追、不换第二只。")
    lines.append("2. 明天（%s）**09:30 开盘**手动卖出，不看盘中涨跌。" % (
        dec.get("exit_date") or "下一交易日"))
    lines.append("3. 不设止盈、不设常规止损；持有期只有一个隔夜。")
    lines.append("")
    lines.append("> 下单与成交由使用者自行完成；本卡片只给方向、仓位比例与卖出时点。")
    return chr(10).join(lines) + chr(10)


def write_artifact(dec, out_dir=TAIL_PICKS_DIR):
    """写 {decision_date}.json 与 {decision_date}.md；返回 (json_path, md_path)。"""
    os.makedirs(out_dir, exist_ok=True)
    day = str(dec.get("decision_date") or beijing_now().strftime("%Y-%m-%d"))
    payload = dict(dec)
    payload["generated_at"] = beijing_now().isoformat()
    json_path = os.path.join(out_dir, f"{day}.json")
    md_path = os.path.join(out_dir, f"{day}.md")
    with open(json_path, "w", encoding="utf-8", newline=chr(10)) as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write(chr(10))
    with open(md_path, "w", encoding="utf-8", newline=chr(10)) as fh:
        fh.write(render_markdown(payload))
    return json_path, md_path


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def _snapshot_saver(received_box):
    """把快照落进 intraday_quotes_v5.db，并在回执里留一行事实。

    「落库成功」和「落库失败」都要看得见：静默吞掉的话，第二天复盘会发现
    昨天到底看没看到行情都说不清。
    """
    def _save(frame, received):
        from scripts import tail_snapshot
        stored = tail_snapshot.save_snapshot(
            frame, received,
            scheduler_run_id="tail_%s" % received.strftime("%Y%m%dT%H%M%S"))
        received_box["snapshot_store"] = stored
        print("[快照] 已落库 %s 行（决策时点合格=%s）"
              % (stored["rows"], stored["decision_eligible"]), flush=True)
    return _save


def _deadline_missed(dec):
    """决策是否已经晚于 14:53。返回一句人话，没晚就返回 None。

    只在实盘路径上判：回放（--replay）用的是历史快照，拿现在的时间去比
    等于每次都判超时。已经不出手（picks 为空）时也不判 —— 空仓结论晚一点
    不伤害任何人。
    """
    if dec.get("replay"):
        return None
    if not dec.get("picks"):
        return None
    now = beijing_now()
    hhmmss = now.hour * 10000 + now.minute * 100 + now.second
    if hhmmss <= DECISION_DEADLINE_HHMMSS:
        return None
    return ("决策完成于 %s，已晚于 %02d:%02d:%02d 的硬 deadline。今天这只票不要买了"
            " —— 追进去的成本已经变了，明天开盘卖的口径不再成立。"
            % (now.strftime("%H:%M:%S"),
               DECISION_DEADLINE_HHMMSS // 10000,
               DECISION_DEADLINE_HHMMSS // 100 % 100,
               DECISION_DEADLINE_HHMMSS % 100))


def _halt_reason(led):
    """熔断理由：账本给诊断句，这里补上「然后呢」。老账本没 reason 时给兜底句。

    诊断与处置分两处写：账本只描述「哪里不对」，卡片负责说「所以停推、等人看」。
    合在一起写会变成「已熔断：…，已熔断，等人工复核」这种叠字。
    """
    return (_halt_why(led) + "，已熔断，等人工复核")


def _halt_why(led):
    """只有诊断句：卡片行前缀已经写了「已熔断」，这里再说一遍就是叠字。"""
    return (led.get("halt_reason")
            or ("连续 %s 笔跑输基准（阈值 %s 笔）"
                % (led.get("halt_streak"), led.get("halt_limit"))))


def apply_halt(dec, ledger=None):
    """熔断时把票清掉——只在卡片上印一行「已熔断」而照样给票，等于没熔断。

    验收 3：连续 10 笔**跑输基准**就自动停止推荐（口径 2026-12-07 改，
    原先盯的是绝对净收益；理由见 tail_ledger.HALT_STREAK 处的注释）。
    卡片是唯一交付物，所以必须在落盘之前动手。
    """
    led = ledger or {}
    if led.get("halted") and dec.get("picks"):
        dec = dict(dec)
        dec["picks"] = []
        dec["halted"] = True
        dec["exit_date"] = None
        dec["note"] = _halt_reason(led)
    if ledger is not None:
        dec["ledger"] = ledger
    return dec


def main(argv=None):
    parser = argparse.ArgumentParser(description="尾盘单票选股（14:50 决策）")
    parser.add_argument("--replay", help="回放库里已有的真实快照（received_at）")
    parser.add_argument("--as-of", help="回放时指定决策日 YYYY-MM-DD，默认取快照日期")
    parser.add_argument("--db", default=KLINE_DB)
    parser.add_argument("--v5-db", default=V5_DB)
    parser.add_argument("--snapshot-db", default=INTRADAY_DB)
    parser.add_argument("--universe-db",
                        default=os.path.join(PROJECT_ROOT, "data", "cache", "universe_v5.db"))
    parser.add_argument("--window", type=int, default=PANEL_WINDOW)
    parser.add_argument("--top", type=int, default=TOP_N)
    parser.add_argument("--rank-by", choices=list(RANK_KEYS), default=None,
                        help="带内排序键，缺省用模块常量 RANK_BY（%s）" % RANK_BY)
    parser.add_argument("--out-dir", default=TAIL_PICKS_DIR)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    t0 = time.monotonic()
    panel, start = load_live_panel(args.db, args.v5_db, args.window)
    t_panel = time.monotonic() - t0
    stored = {}
    if args.replay:
        snap, received = snapshot_from_db(args.snapshot_db, args.replay)
    else:
        snap, received = snapshot_live(args.universe_db,
                                       saver=None if args.dry_run
                                       else _snapshot_saver(stored))
    t_snap = time.monotonic() - t0 - t_panel
    day = args.as_of or received[:10]
    rank_by = args.rank_by or RANK_BY
    scores = None
    t_fac = 0.0
    if rank_by == "score":
        t_fac0 = time.monotonic()
        try:
            scores = factor_scores(panel, day)
        except Exception as exc:                     # noqa: BLE001
            # 因子算不出来不能当作「今天没有票」，但也不能因此错过 14:53：退回量比，
            # 并把这件事印在卡片上——静默降级会让人以为买的是同一条规则。
            print("[warn] 因子分数不可用（%s），本次退回量比排序" % exc, flush=True)
            rank_by, scores = "vr", None
        else:
            if len(scores) == 0:
                print("[warn] 因子分数为空，本次退回量比排序", flush=True)
                rank_by, scores = "vr", None
        t_fac = time.monotonic() - t_fac0
    dec = select_tail(panel, snap, day, top_n=args.top, snapshot_at=received,
                      scores=scores, rank_by=rank_by)
    if args.replay:
        # 回放用的是历史快照，拿现在的时间去比 deadline 等于每次必判超时。
        dec["replay"] = True
    dec["panel_window_start"] = str(start)[:10]
    dec["panel_days"] = int(len(panel["close"].index))
    dec["elapsed_panel_s"] = round(t_panel, 1)
    dec["elapsed_snapshot_s"] = round(t_snap, 1)
    dec["elapsed_factor_s"] = round(t_fac, 1)
    dec["elapsed_total_s"] = round(time.monotonic() - t0, 1)
    if stored.get("snapshot_store"):
        dec["snapshot_store"] = stored["snapshot_store"]
    if dec.get("picks"):
        nxt = next_trading_day(datetime.strptime(day, "%Y-%m-%d").date())
        dec["exit_date"] = str(nxt) if nxt else None
    else:
        dec["exit_date"] = None
    dec = apply_halt(dec, _ledger_summary())
    _late = _deadline_missed(dec)
    if _late:
        dec["deadline_missed"] = _late
    print(render_text(dec), flush=True)
    print("[耗时] 面板 %.1fs ｜ 快照 %.1fs ｜ 因子 %.1fs ｜ 合计 %.1fs" % (
        t_panel, t_snap, t_fac, dec["elapsed_total_s"]), flush=True)
    if _late:
        print("[deadline] %s" % _late, flush=True)
    if args.dry_run:
        print("[dry-run] 未落盘", flush=True)
        return 0
    json_path, md_path = write_artifact(dec, args.out_dir)
    print("[落盘] %s" % json_path, flush=True)
    print("[落盘] %s" % md_path, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
