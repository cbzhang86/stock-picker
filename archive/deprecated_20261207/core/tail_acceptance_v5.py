# -*- coding: utf-8 -*-
"""尾盘产品的样本外验收：低流动性带 + 带内 top1，持有到次日开盘。

为什么另起一个模块
------------------
core/hold4_acceptance_v5.py 验收的是"次日开盘买、持 4 日"这条历史链路，
而产品口径（docs/产品定义_20261206.md）是 **T 日尾盘买、T+1 开盘卖**，
持有期就是一个隔夜。两者共用成本模型，但收益列、选股规则完全不同：
hold4 用加权分数取 top-N；产品用"成交额分位带 + 带内 top1"取 1 只。
带内排序键 2026-12-07 从"量比最小"换成"加权分数最高"（`rank_by` 参数，
默认仍是 vr 以便与历史报告对账），两份报告见 data/reports/。

本模块只做一件事：把这条规则放到**可成交宇宙**上、用**扣完成本的隔夜净收益**，
在不同带宽下逐一复算，并对默认带宽跑 research_gate 的配对 bootstrap。
它不选参数、不写权重、不放行生产。

三个必须写进报告的口径差异
--------------------------
1) 历史面板用收盘量/额，实盘用的是 T 日 14:50 快照；两者选票重叠 69.7%，
   所以 point_in_time_verified 默认 False，只有人工复核过重叠研究才允许置 True。
2) 买入价用 T 日收盘价，实盘是 14:53-14:57 的手动成交价。
3) 带宽是本次同时检验的多个候选，挑最好的一档必然带选择偏差。
4) 择时闸门（全市场等权净值是否站在 MA20 之上）历史上只能用收盘价推当日等权
   涨跌，实盘用的是 14:50 快照的等权涨跌；闸门关掉的日子生产不交易，验收也剔掉。
"""
from __future__ import annotations

import json
import math
import os
from datetime import datetime

import numpy as np
import pandas as pd

from core.oos_validator import (
    COMMISSION, SLIPPAGE, STAMP_DUTY, TRANSFER_FEE, OOSValidator, RET_OVERNIGHT,
)
from core.research_gate import compare_candidate
from core.trading_calendar import is_trading_day_readonly

#: 同时检验的带宽（成交额 20 日均值分位）；不做网格搜索
BAND_CANDIDATES = (0.10, 0.15, 0.20, 0.30)
DEFAULT_BAND = 0.15
DEFAULT_TOP_N = 1
DEFAULT_MIN_BAND = 8
DEFAULT_MIN_DAYS = 60
VOL_WINDOW = 20
AMT_WINDOW = 20
VOL_MIN_PERIODS = 10
AMT_MIN_PERIODS = 10
REPORT_PREFIX = 'tail_acceptance_'
STALE_DAYS = 14
#: 带内排序键：'vr'=量比最小（当前生产口径），'score'=加权分数最高（2026-12-07 实测更优）
RANK_KEYS = ('vr', 'score')
DEFAULT_RANK_BY = 'vr'
RANK_NOTE = {
    'vr': '带内量比最小（生产当前口径）',
    'score': '带内加权分数最高（时点安全因子）',
}
#: 择时闸门的均线窗口（与 scripts/tail_pick.py 的 rolling(20) 一致）
GATE_WINDOW = 20
UNIVERSE_NOTE = ('tradable_mask（非 ST 代理 / 非收盘封板 / 非次日一字板开盘） + 生产池（与 scripts/tail_pick.py 的 POOL_* 一致）')
FENCE = chr(96) * 3
GATE_NOTE = '全市场等权净值 > 自身 {}-日均线才开（与 scripts/tail_pick.py 同一条口径）'
GATE_CAVEAT = ('择时闸门按收盘价推当日等权涨跌，实盘是 14:50 快照；'
               '闸门关闭日按生产口径不计入策略序列，序列因此不连续')

#: 生产池条件，逐项对齐 scripts/tail_pick.py（tests 里有用例钉住不许漂移）。
#: 带内分位必须在**池内**算：生产取的是「20 日均额 >= 5000 万」那批票里的最低 15%，
#: 若在全市场可成交宇宙里取最低 15%，拿到的是另一批更小的票，验收的就不是同一条规则。
POOL_MIN_AGE = 80
POOL_MIN_AMT20 = 5e7
POOL_MIN_PRICE = 2.0
POOL_MAX_ABS_RET1 = 0.095
POOL_MIN_SIZE = 300
PRODUCTION_POOL = {
    'min_age': POOL_MIN_AGE,
    'min_amt20': POOL_MIN_AMT20,
    'min_price': POOL_MIN_PRICE,
    'max_abs_ret1': POOL_MAX_ABS_RET1,
    'min_size': POOL_MIN_SIZE,
}
#: 合成面板/单元测试用的宽松池：只保留「可成交 + 分位」这层，不套生产阈值。
RELAXED_POOL = {
    'min_age': 0,
    'min_amt20': 0.0,
    'min_price': 0.0,
    'max_abs_ret1': 1e9,
    'min_size': 1,
}


def cost_factors():
    """买入/卖出乘数；与 core.oos_validator 的 RET_HOLD* 完全同一套成本。"""
    buy = (1.0 + SLIPPAGE) * (1.0 + COMMISSION + TRANSFER_FEE)
    sell = (1.0 - SLIPPAGE) * (1.0 - COMMISSION - TRANSFER_FEE - STAMP_DUTY)
    return buy, sell


def net_overnight(panel, ret_col=RET_OVERNIGHT):
    """把裸跳空收益换成扣完全部成本的净收益（百分点）。

    RET_OVERNIGHT 是 (次开/今收 - 1)*100，不含成本；这里乘上买卖乘数，
    等价于"今收买入、次日开盘卖出"的可实现净收益。
    """
    if ret_col not in panel.columns:
        raise ValueError('面板缺少收益列 ' + str(ret_col))
    raw = pd.to_numeric(panel[ret_col], errors='coerce').to_numpy(dtype='float64')
    buy, sell = cost_factors()
    net = ((1.0 + raw / 100.0) * (sell / buy) - 1.0) * 100.0
    return pd.Series(net, index=panel.index)


def _daily_cross_section(panel):
    """逐日横截面：全市场等权涨跌幅 + 可成交等权涨跌幅（一次排序算完）。

    「全市场」与 scripts/tail_pick.py 的 close.pct_change().mean(axis=1) 等价：
    按 code 内相邻收盘价算，缺前收的样本跳过。
    「可成交」再加上 量>0 / 额>0 / 价>0，对应生产当日 ret1[tradable].mean()。
    """
    for column in ('code', 'date', 'close', 'volume', 'amount'):
        if column not in panel.columns:
            raise ValueError('面板缺少列 ' + str(column))
    work = pd.DataFrame({
        'code': panel['code'].to_numpy(),
        'date': pd.to_datetime(panel['date'].to_numpy()),
        'close': pd.to_numeric(panel['close'], errors='coerce').to_numpy(dtype='float64'),
        'volume': pd.to_numeric(panel['volume'], errors='coerce').to_numpy(dtype='float64'),
        'amount': pd.to_numeric(panel['amount'], errors='coerce').to_numpy(dtype='float64'),
    })
    work = work.sort_values(['code', 'date'], kind='mergesort')
    prev = work.groupby('code', sort=False)['close'].shift(1).to_numpy(dtype='float64')
    close = work['close'].to_numpy(dtype='float64')
    with np.errstate(invalid='ignore', divide='ignore'):
        work['ret1'] = close / prev - 1.0
    volume = work['volume'].to_numpy(dtype='float64')
    amount = work['amount'].to_numpy(dtype='float64')
    tradable = ((volume > 0) & (amount > 0) & np.isfinite(close) & (close > 0)
                & np.isfinite(prev))
    all_mean = work.groupby('date', sort=True)['ret1'].mean().sort_index()
    trad_mean = (work.loc[tradable].groupby('date', sort=True)['ret1']
                 .mean().sort_index())
    return all_mean, trad_mean


def market_series(panel):
    """全市场等权净值（与 scripts/tail_pick.py 的 mkt 同一条序列）。"""
    all_mean, _ = _daily_cross_section(panel)
    return (1.0 + all_mean.fillna(0.0)).cumprod()


def gate_states(panel, *, window=GATE_WINDOW):
    """逐日择时闸门：1.0=开、0.0=关、NaN=历史不足（生产按不出手处理）。

    复刻 scripts/tail_pick.py:316-324——净值历史只到 T-1，T 日净值用当日
    **可成交**等权涨跌推出来，再与「T-1 起的 window-1 个点 + T 日」的均值比。
    """
    if not isinstance(window, int) or isinstance(window, bool) or window < 2:
        raise ValueError('闸门均线窗口必须是 >= 2 的整数')
    all_mean, trad_mean = _daily_cross_section(panel)
    mkt = (1.0 + all_mean.fillna(0.0)).cumprod()
    hist = mkt.shift(1)
    today = hist * (1.0 + trad_mean.reindex(mkt.index).fillna(0.0))
    ma = (hist.rolling(window - 1).sum() + today) / float(window)
    values = []
    for left, right in zip(today.to_numpy(dtype='float64'), ma.to_numpy(dtype='float64')):
        values.append(float(left > right) if (np.isfinite(left) and np.isfinite(right))
                      else float('nan'))
    return pd.Series(values, index=mkt.index, dtype='float64')


def _gated_calendar(is_trading_day, states, flags):
    """把真实交易日历与「闸门当天是否开启」合起来，供 research_gate 校验序列覆盖。

    research_gate 会逐天断言「callable 说 True 的日子必须全在序列里、说 False 的
    必须不在」。闸门关闭日生产不交易、序列里本就没有它们，若直接用真实日历会误报
    「交易日历未知或日收益序列缺失」。因此这里给出的日历是「交易日 ∩ 闸门开启」，
    断言语义不变：每个闸门开启的交易日都必须出现在序列里。
    """
    if not callable(is_trading_day):
        return None
    opened = set(pd.Timestamp(day) for day in states.index[flags])

    def calendar(day):
        base = is_trading_day(day)
        if base is None:
            return None
        return bool(base) and pd.Timestamp(day) in opened

    return calendar


def pool_config(pool=None):
    """规范化池配置：缺项按生产默认补齐，非法值直接拒绝。"""
    config = dict(PRODUCTION_POOL if pool is None else pool)
    for key in PRODUCTION_POOL:
        config.setdefault(key, PRODUCTION_POOL[key])
    config['min_size'] = int(config['min_size'])
    if config['min_size'] < 1:
        raise ValueError('池内最少只数必须为正')
    return config


def pool_note(config):
    """一句话写清池条件（进报告，避免读者以为验收的是全市场）。"""
    return ('上市 >= {:.0f} 个交易日 · 20 日均额 >= {:.0f} 万 · 股价 > {:.1f} 元 ·'
            ' |当日涨跌| < {:.1%} · 池内 >= {:.0f} 只').format(
        float(config['min_age']), float(config['min_amt20']) / 1e4,
        float(config['min_price']), float(config['max_abs_ret1']),
        float(config['min_size']))


def prepared_frame(panel, *, ret_col=RET_OVERNIGHT, pool=None):
    """生产池 + 净隔夜收益 + 量比 + 池内成交额分位；返回 [code,date,ret,vr,amt20,rank]。

    pool 默认 PRODUCTION_POOL，与 scripts/tail_pick.py 的 POOL_* 逐项一致。
    分位必须在**池内**算：生产是「20 日均额 >= 5000 万」那批票里取成交额最低的一档，
    若在全市场可成交宇宙里取最低 15%，选出来的是另一批更小的票，验的就不是同一条
    规则（2026-12-06 实测：全宇宙口径 band15 为 -1.06%/日，生产池口径约 -0.47%/日）。
    """
    config = pool_config(pool)
    for column in ('code', 'date', 'volume', 'amount', 'close'):
        if column not in panel.columns:
            raise ValueError('面板缺少列 ' + str(column))
    # 掩码必须按**位置**贴回，不能按索引标签：panel 的 index 往往不是 0..n-1
    # （读 pickle/切窗后常带空洞），按标签 reindex 会把掩码整体错位，
    # 让不可成交的一字板混进可成交宇宙，把小样本噪声做成显著正收益。
    tradable = np.asarray(OOSValidator.tradable_mask(panel).to_numpy(dtype=bool), dtype=bool)
    if tradable.shape[0] != len(panel):
        raise ValueError('可成交掩码与面板行数不一致')
    work = pd.DataFrame({
        'code': panel['code'].to_numpy(),
        'date': pd.to_datetime(panel['date'].to_numpy()),
        'volume': pd.to_numeric(panel['volume'], errors='coerce').to_numpy(dtype='float64'),
        'amount': pd.to_numeric(panel['amount'], errors='coerce').to_numpy(dtype='float64'),
        'close': pd.to_numeric(panel['close'], errors='coerce').to_numpy(dtype='float64'),
        'ret': net_overnight(panel, ret_col).to_numpy(dtype='float64'),
        'tradable': tradable,
    })
    work = work.sort_values(['code', 'date'], kind='mergesort')
    grouped = work.groupby('code', sort=False)
    vol20 = grouped['volume'].transform(
        lambda series: series.rolling(VOL_WINDOW, min_periods=VOL_MIN_PERIODS).mean())
    amt20 = grouped['amount'].transform(
        lambda series: series.rolling(AMT_WINDOW, min_periods=AMT_MIN_PERIODS).mean())
    prev_close = grouped['close'].shift(1)
    work['vr'] = work['volume'] / vol20.replace(0.0, np.nan)
    work['amt20'] = amt20
    # 当日涨跌与「本面板内已出现的 bar 数」都按 code 内时间顺序算。
    # age 数的是**本面板里**的 bar 数，不是自上市以来：调用方必须预留
    # >= min_age 个交易日的预热窗口，否则前 80 天会把整池判成新股（CLI 的 warmup）。
    work['ret1'] = work['close'].to_numpy(dtype='float64') / prev_close.to_numpy(
        dtype='float64') - 1.0
    work['age'] = grouped.cumcount().to_numpy(dtype='float64') + 1.0
    keep = (work['tradable'].to_numpy(dtype=bool)
            & np.isfinite(work['ret'].to_numpy(dtype='float64'))
            & np.isfinite(work['vr'].to_numpy(dtype='float64'))
            & np.isfinite(work['amt20'].to_numpy(dtype='float64'))
            & (work['amt20'].to_numpy(dtype='float64') > 0))
    frame = work.loc[keep, ['code', 'date', 'ret', 'vr', 'amt20',
                            'close', 'ret1', 'age']].copy()
    if frame.empty:
        raise ValueError('可成交宇宙没有可用样本')
    pooled = ((frame['age'].to_numpy(dtype='float64') >= float(config['min_age']))
              & (frame['amt20'].to_numpy(dtype='float64') >= float(config['min_amt20']))
              & (frame['close'].to_numpy(dtype='float64') > float(config['min_price']))
              & (np.abs(frame['ret1'].to_numpy(dtype='float64'))
                 < float(config['max_abs_ret1'])))
    frame = frame.loc[pooled, ['code', 'date', 'ret', 'vr', 'amt20']].copy()
    if frame.empty:
        raise ValueError('生产池没有可用样本（预热窗口不足或阈值过严）')
    sizes = frame.groupby('date').size()
    keep_days = sizes[sizes >= int(config['min_size'])].index
    frame = frame[frame['date'].isin(keep_days)]
    if frame.empty:
        raise ValueError('池内只数不足 min_size，没有任何可用交易日')
    frame['rank'] = frame.groupby('date')['amt20'].rank(pct=True)
    return frame.reset_index(drop=True)


def lagged_factors(panel, keys, lag):
    """把因子列在**每只票内部**整体后移 lag 根，复刻「T 日收盘前决策」的约束。

    跨票绝不能串行：因子是日线自算的，整表 shift 会把上一只票的末日值搬到
    下一只票的首日（A 的历史变成 B 的今天）。lag<=0 时原样返回，不复制。
    """
    lag = int(lag)
    if lag <= 0:
        return panel
    grouped = panel.groupby('code', sort=False)
    source = panel.copy()
    for name in keys:
        if name in panel.columns:
            source[name] = grouped[name].shift(lag).to_numpy()
    return source


def attach_scores(frame, scores):
    """把加权分数贴到 prepared_frame 上，按 (code, date) 对齐而不是按行号。

    scores 可以是 index=(code, date) 的 Series，也可以是与 frame 同序的数组；
    贴不上的一律 NaN，由 select_band(rank_by='score') 自己剔掉，绝不回填常数
    （回填会把「没有因子」伪装成「因子中性」）。
    """
    work = frame.copy()
    if isinstance(scores, pd.Series) and isinstance(scores.index, pd.MultiIndex):
        key = pd.MultiIndex.from_arrays([
            work['code'].astype(str).to_numpy(),
            pd.to_datetime(work['date']).to_numpy()])
        work['score'] = pd.Series(np.asarray(scores, dtype='float64'),
                                  index=scores.index).reindex(key).to_numpy(dtype='float64')
    else:
        values = np.asarray(scores, dtype='float64')
        if values.shape[0] != len(work):
            raise ValueError('分数与走势帧行数不一致')
        work['score'] = values
    return work


def select_band(frame, *, band_pct=DEFAULT_BAND, top_n=DEFAULT_TOP_N,
                min_band=DEFAULT_MIN_BAND, rank_by=DEFAULT_RANK_BY):
    """带内取 top_n；返回 (picks, 带内只数序列)。

    rank_by='vr' 按量比升序（生产当前口径）；rank_by='score' 按加权分数降序。
    2026-12-07 实测（同一低流动性带、同一批可成交样本、同样扣成本）：
    带内量比最小相对带内等权是 **−0.1839%/日（t=−3.21）**，换成分数最高是
    **+0.0496%/日（t=+2.10）**——负 alpha 出在排序键上，不在带上。
    并列时一律按 code 升序，保证结果可复现。
    """
    if not 0 < band_pct <= 1:
        raise ValueError('band_pct 必须在 (0, 1] 内')
    if not isinstance(top_n, int) or isinstance(top_n, bool) or top_n < 1:
        raise ValueError('top_n 必须是正整数')
    if not isinstance(min_band, int) or isinstance(min_band, bool) or min_band < 1:
        raise ValueError('min_band 必须是正整数')
    if rank_by not in RANK_KEYS:
        raise ValueError('rank_by 只能是 ' + ' / '.join(RANK_KEYS))
    if rank_by == 'score' and 'score' not in frame.columns:
        raise ValueError('rank_by=score 需要 frame 带 score 列（先调 attach_scores）')
    band = frame[frame['rank'] < band_pct]
    if rank_by == 'score':
        band = band[np.isfinite(band['score'].to_numpy(dtype='float64'))]
        order, ascending = ['date', 'score', 'code'], [True, False, True]
    else:
        order, ascending = ['date', 'vr', 'code'], [True, True, True]
    sizes = band.groupby('date').size().sort_index()
    eligible = sizes[sizes >= min_band].index
    usable = band[band['date'].isin(eligible)]
    picks = (usable.sort_values(order, ascending=ascending, kind='mergesort')
             .groupby('date', sort=True).head(top_n))
    return picks, sizes


def summarize(series):
    """日均净收益（百分点）/ t 值 / 胜率 / 中位数 / 累计。"""
    values = np.asarray(series, dtype='float64')
    n = int(values.size)
    if n == 0:
        return {'n_days': 0}
    mean = float(values.mean())
    std = float(values.std(ddof=1)) if n > 1 else float('nan')
    t_stat = mean / (std / math.sqrt(n)) if n > 1 and std > 0 else float('nan')
    return {
        'n_days': n,
        'mean_daily_pct': mean,
        'median_daily_pct': float(np.median(values)),
        't_stat': t_stat,
        'win_rate': float((values > 0).mean()),
        'cum_pct': float(values.sum()),
    }


def by_year(series):
    """按自然年切分同一口径的统计量。"""
    frame = pd.Series(np.asarray(series, dtype='float64'),
                      index=pd.DatetimeIndex(series.index))
    return {str(int(year)): summarize(chunk)
            for year, chunk in frame.groupby(frame.index.year)}


def evaluate_tail_acceptance(panel, *, bands=BAND_CANDIDATES, band_pct=DEFAULT_BAND,
                             top_n=DEFAULT_TOP_N, min_band=DEFAULT_MIN_BAND,
                             min_days=DEFAULT_MIN_DAYS, seed=0, is_trading_day=None,
                             execution_verified=True, point_in_time_verified=False,
                             oos_start=None, oos_end=None, ret_col=RET_OVERNIGHT,
                             pool=None, timing_gate=True, gate_window=GATE_WINDOW,
                             rank_by=DEFAULT_RANK_BY, score_lag=0):
    """逐带宽复算，并对默认带宽跑 research_gate。返回可落盘的证据字典。

    基准是**生产池等权**（不是全市场）：生产每天都在池内选票，拿全市场当基准会把
    「池本身偏小盘」的收益算成 alpha。池条件由 pool 决定，默认与 tail_pick.POOL_* 一致。

    timing_gate 默认 True：生产在闸门关闭的日子一律不出手，验收若把那些日子也算进
    策略序列，验的就不是生产实际会走的路。闸门只在**统计口径**上过滤交易日，
    带宽分位仍在池内逐日算（分位是横截面量，与闸门无关）。

    rank_by 决定带内怎么挑票：'vr'=量比最小（生产当前口径），'score'=加权分数
    最高（需要面板带时点安全因子，缺列会在 select_band 里报错）。两者对比见
    data/reports/tail_acceptance_*.md 的双口径小节。

    score_lag 把全部时点因子在**每只票内部**整体后移若干根，用来复刻「14:50 决策时
    T 日还没收盘」的约束：lag=1 表示只用 T-1 及更早的日线。2026-12-07 实测 lag=1
    相对 lag=0 只掉 0.02 个百分点（超额 +0.1601% → +0.1382%，t +6.14 → +4.78），
    所以生产不必依赖当日盘中因子。
    """
    if is_trading_day is None:
        is_trading_day = is_trading_day_readonly
    if rank_by not in RANK_KEYS:
        raise ValueError('rank_by 只能是 ' + ' / '.join(RANK_KEYS))
    config = pool_config(pool)
    frame_all = prepared_frame(panel, ret_col=ret_col, pool=config)
    if int(score_lag) != score_lag or int(score_lag) < 0:
        raise ValueError('score_lag 必须是 >= 0 的整数')
    score_lag = int(score_lag)
    if rank_by == 'score':
        from core.hold4_acceptance_v5 import PROXY_KEYS, score_panel
        from core.scoring_model import ScoringModel
        source = lagged_factors(panel, PROXY_KEYS, score_lag)
        raw = score_panel(source, ScoringModel().get_weights('short'), PROXY_KEYS)
        key = pd.MultiIndex.from_arrays([
            panel['code'].astype(str).to_numpy(),
            pd.to_datetime(panel['date']).to_numpy()])
        frame_all = attach_scores(
            frame_all, pd.Series(np.asarray(raw, dtype='float64'), index=key))
    timing = {'enabled': bool(timing_gate), 'window': int(gate_window),
              'note': GATE_NOTE.format(int(gate_window))}
    frame = frame_all
    calendar = is_trading_day
    if timing_gate:
        states = gate_states(panel, window=gate_window)
        values = states.to_numpy(dtype='float64')
        flags = np.nan_to_num(values, nan=0.0) > 0.5
        unknown = int(np.isnan(values).sum())
        opened = int(flags.sum())
        timing.update({
            'days_open': opened,
            'days_closed': int(len(flags) - opened - unknown),
            'days_unknown': unknown,
            'open_ratio': (float(opened) / float(len(flags))) if len(flags) else float('nan'),
        })
        frame = frame_all[frame_all['date'].isin(states.index[flags])]
        if frame.empty:
            raise ValueError('择时闸门在样本内从未开启，没有任何可用交易日')
        calendar = _gated_calendar(is_trading_day, states, flags)
        timing['calendar_note'] = '交易日历按「交易日 ∩ 闸门开启」校验'
    baseline = frame.groupby('date', sort=True)['ret'].mean()
    rows = []
    for candidate in tuple(bands) if bands else (band_pct,):
        picks, sizes = select_band(frame, band_pct=candidate, top_n=top_n,
                                   min_band=min_band, rank_by=rank_by)
        strategy = picks.groupby('date', sort=True)['ret'].mean()
        rows.append({
            'band_pct': float(candidate),
            'stats': summarize(strategy),
            'by_year': by_year(strategy),
            'days_with_picks': int(strategy.size),
            'days_skipped': int((sizes >= min_band).sum() - strategy.size),
            'band_size_median': float(sizes.median()) if len(sizes) else float('nan'),
        })
    primary_row = next((row for row in rows if abs(row['band_pct'] - band_pct) < 1e-12),
                       rows[0])
    picks, sizes = select_band(frame, band_pct=primary_row['band_pct'], top_n=top_n,
                               min_band=min_band, rank_by=rank_by)
    strategy = picks.groupby('date', sort=True)['ret'].mean()
    if strategy.empty:
        raise ValueError('默认带宽下没有任何可用交易日（带内只数不足 min_band 或分位过窄）')
    if timing_gate:
        raw_picks, _ = select_band(frame_all, band_pct=primary_row['band_pct'],
                                   top_n=top_n, min_band=min_band, rank_by=rank_by)
        raw_series = raw_picks.groupby('date', sort=True)['ret'].mean()
        timing['ungated_reference'] = {
            'band_pct': float(primary_row['band_pct']),
            'strategy': summarize(raw_series),
            'baseline_mean_daily_pct': float(
                frame_all.groupby('date', sort=True)['ret'].mean().mean()),
        }
    common = strategy.index.intersection(baseline.index)
    # 门禁声明的窗口必须与日收益序列的首尾逐日对齐（research_gate 会逐天校验交易日历）；
    # 操作员请求的区间单独记录，不直接当声明用。
    derived_start, derived_end = common.min(), common.max()
    gate = compare_candidate(
        strategy.reindex(common), baseline.reindex(common), common,
        execution_verified=bool(execution_verified),
        point_in_time_verified=bool(point_in_time_verified),
        is_trading_day=calendar,
        min_days=min_days,
        seed=seed,
        oos_start=derived_start,
        oos_end=derived_end,
    )
    buy, sell = cost_factors()
    caveats = [
        '历史面板用收盘量/额，实盘用 T 日 14:50 快照，选票重叠约 69.7%',
        '买入价按 T 日收盘价，实盘是 14:53-14:57 手动成交价',
        '同时检验了 {} 个带宽候选，挑最好的一档带选择偏差'.format(len(rows)),
        '池条件的 age 按本面板内已出现的 bar 数算，调用方须预留 >= {} 个交易日的预热窗口'
        .format(int(config['min_age'])),
    ]
    if timing_gate:
        caveats.append(GATE_CAVEAT)
    if rank_by == 'score':
        caveats.append('排序键用加权分数（hot_theme 等快照类因子不可得，'
                       '只含 K 线自算因子）；生产已于 2026-12-07 换成同一条键，'
                       '剩下的差异只在回测用收盘量额、实盘用 14:50 快照')
        if score_lag:
            caveats.append('分数在每只票内部整体后移 {} 根，只用 T-{} 及更早的日线；'
                           '池内分位与量比仍用 T 日收盘量额'.format(score_lag, score_lag))
    return {
        'version': 1,
        'created_at': datetime.now().isoformat(timespec='seconds'),
        'oos_start': str(pd.Timestamp(derived_start).date()),
        'oos_end': str(pd.Timestamp(derived_end).date()),
        'requested_start': None if oos_start is None else str(pd.Timestamp(oos_start).date()),
        'requested_end': None if oos_end is None else str(pd.Timestamp(oos_end).date()),
        'window_note': _window_note(oos_start, oos_end, derived_start, derived_end),
        'observations': int(strategy.size),
        'top_n': int(top_n),
        'min_band': int(min_band),
        'band_pct': float(primary_row['band_pct']),
        'ret_col': ret_col,
        'universe': UNIVERSE_NOTE,
        'pool': config,
        'pool_note': pool_note(config),
        'rank_by': rank_by,
        'rank_note': RANK_NOTE[rank_by],
        'score_lag': int(score_lag),
        'baseline_note': '生产池等权隔夜（池内全部可成交样本，每日等权）',
        'cost_buy': buy,
        'cost_sell': sell,
        'round_trip_pct': (1.0 - sell / buy) * 100.0,
        'bands': rows,
        'strategy': primary_row['stats'],
        'baseline': summarize(baseline),
        'baseline_by_year': by_year(baseline),
        'by_year': primary_row['by_year'],
        'gate': gate,
        'timing_gate': timing,
        'caveats': caveats,
    }


def _window_note(requested_start, requested_end, derived_start, derived_end):
    """声明窗口与实际序列不一致时的口径说明。"""
    if requested_start is None and requested_end is None:
        return '未声明请求窗口，以序列实际首尾为准'
    left = '未声明' if requested_start is None else str(pd.Timestamp(requested_start).date())
    right = '未声明' if requested_end is None else str(pd.Timestamp(requested_end).date())
    if (requested_start is None or pd.Timestamp(requested_start) == derived_start) and (
            requested_end is None or pd.Timestamp(requested_end) == derived_end):
        return '请求窗口与实际序列一致'
    return ('请求窗口 {} → {}，实际可用序列 {} → {}'
            '（可成交过滤与 T+1 开盘可用性会截掉首尾几天）').format(
                left, right, pd.Timestamp(derived_start).date(),
                pd.Timestamp(derived_end).date())


def _fmt_pct(value):
    try:
        return '{:+.4f}%'.format(float(value))
    except (TypeError, ValueError):
        return 'n/a'


def _fmt_t(value):
    try:
        return '{:+.2f}'.format(float(value))
    except (TypeError, ValueError):
        return 'n/a'


def _lag_suffix(report):
    """排序键只用历史日线时在规则行上显式标注，避免被当成「用到当日收盘」。"""
    lag = int(report.get('score_lag') or 0)
    return '' if lag <= 0 else '（分数只用到 T-{} 的日线）'.format(lag)


def render_markdown(report):
    """渲染成人可复核的 Markdown（字段与 JSON 一一对应）。"""
    gate = report.get('gate') or {}
    comparison = gate.get('comparison') or {}
    strategy = report.get('strategy') or {}
    baseline = report.get('baseline') or {}
    timing = report.get('timing_gate') or {}
    if timing.get('enabled'):
        gate_line = '- 择时闸门：{}（开 {} 天 / 关 {} 天 / 历史不足 {} 天）'.format(
            timing.get('note') or '', timing.get('days_open'),
            timing.get('days_closed'), timing.get('days_unknown'))
    else:
        gate_line = '- 择时闸门：未启用（纯选股口径，闸门关闭日也算进序列）'
    lines = [
        '# 尾盘产品样本外验收（隔夜口径，band={:.0%}）'.format(report.get('band_pct') or 0.0),
        '',
        '- 生成时间：{}'.format(report.get('created_at')),
        '- 样本外区间：{} → {}（{} 个交易日）'.format(
            report.get('oos_start'), report.get('oos_end'), report.get('observations')),
        '- 规则：成交额 20 日均值分位低于带宽 → {} top{}，次日开盘卖出{}'.format(
            report.get('rank_note') or '带内量比最小', report.get('top_n'),
            _lag_suffix(report)),
        '- 宇宙：{}'.format(report.get('universe')),
        '- 池条件：{}'.format(report.get('pool_note') or ''),
        '- 窗口口径：{}'.format(report.get('window_note') or ''),
        '- 成本：往返 {:.4f}%（买 x{:.6f} / 卖 x{:.6f}）'.format(
            report.get('round_trip_pct') or 0.0, report.get('cost_buy') or 0.0,
            report.get('cost_sell') or 0.0),
        gate_line,
        '',
        '## 结论',
        '',
        '- 门禁：**{}**'.format('通过' if gate.get('passed') else '未通过'),
        '- 策略日均：{}（t={}，胜率 {:.1f}%，n={}）'.format(
            _fmt_pct(strategy.get('mean_daily_pct')), _fmt_t(strategy.get('t_stat')),
            100 * (strategy.get('win_rate') or 0), strategy.get('n_days')),
        '- 基准日均（{}）：{}'.format(
            report.get('baseline_note') or '基准',
            _fmt_pct(baseline.get('mean_daily_pct'))),
        '- 日均超额：{}，95% CI = [{}, {}]'.format(
            _fmt_pct(comparison.get('mean_daily_difference')),
            _fmt_pct(comparison.get('ci_low')), _fmt_pct(comparison.get('ci_high'))),
    ]
    reference = (timing.get('ungated_reference') or {}).get('strategy') or {}
    if reference:
        lines.append('- 不择时参考：{}（胜率 {:.1f}%，n={}；同一带宽的全部交易日）'.format(
            _fmt_pct(reference.get('mean_daily_pct')),
            100 * (reference.get('win_rate') or 0), reference.get('n_days')))
    reasons = gate.get('reasons') or []
    if reasons:
        lines += ['', '### 门禁未通过项', ''] + ['- {}'.format(item) for item in reasons]
    lines += ['', '## 带宽敏感度', '',
              '| 带宽 | 交易日 | 策略日均 | t | 胜率 | 带内中位只数 |',
              '|---|---|---|---|---|---|']
    for row in report.get('bands') or []:
        stats = row.get('stats') or {}
        lines.append('| {:.0%} | {} | {} | {} | {:.1f}% | {:.0f} |'.format(
            row.get('band_pct') or 0.0, stats.get('n_days'),
            _fmt_pct(stats.get('mean_daily_pct')), _fmt_t(stats.get('t_stat')),
            100 * (stats.get('win_rate') or 0), row.get('band_size_median') or 0.0))
    lines += ['', '## 分年（默认带宽）', '',
              '| 年度 | 交易日 | 策略日均 | 策略 t | 基准日均 | 超额 |',
              '|---|---|---|---|---|---|']
    for year, stats in (report.get('by_year') or {}).items():
        base = (report.get('baseline_by_year') or {}).get(year) or {}
        excess = (stats.get('mean_daily_pct') or 0) - (base.get('mean_daily_pct') or 0)
        lines.append('| {} | {} | {} | {} | {} | {} |'.format(
            year, stats.get('n_days'), _fmt_pct(stats.get('mean_daily_pct')),
            _fmt_t(stats.get('t_stat')), _fmt_pct(base.get('mean_daily_pct')),
            _fmt_pct(excess)))
    lines += ['', '## 口径警示', ''] + ['- {}'.format(item)
                                        for item in (report.get('caveats') or [])]
    lines += ['', '## 复算方式', '', FENCE,
              'python scripts/run_tail_acceptance.py --start <起> --end <止>', FENCE]
    return '\n'.join(lines) + '\n'


def write_report(report, out_dir, prefix=REPORT_PREFIX):
    """落盘 JSON + Markdown，返回 (json_path, md_path)。"""
    os.makedirs(out_dir, exist_ok=True)
    stamp = '{}_{}'.format(report.get('oos_start'), report.get('oos_end'))
    base = os.path.join(out_dir, '{}{}'.format(prefix, stamp))
    json_path, md_path = base + '.json', base + '.md'
    with open(json_path, 'w', encoding='utf-8') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2, sort_keys=True)
        stream.write('\n')
    with open(md_path, 'w', encoding='utf-8') as stream:
        stream.write(render_markdown(report))
    return json_path, md_path


def load_latest_report(out_dir, prefix=REPORT_PREFIX):
    """取最新一份验收报告（按 mtime）。"""
    if not os.path.isdir(out_dir):
        return None
    names = [n for n in os.listdir(out_dir)
             if n.startswith(prefix) and n.endswith('.json')]
    if not names:
        return None
    newest = max(names, key=lambda n: os.path.getmtime(os.path.join(out_dir, n)))
    try:
        with open(os.path.join(out_dir, newest), 'r', encoding='utf-8') as stream:
            return json.load(stream)
    except (OSError, ValueError):
        return None


def should_rerun(report, today=None, stale_days=STALE_DAYS):
    """没有报告 / 报告过期 → 需要重跑。"""
    if not report:
        return True, '没有历史验收报告'
    minted = report.get('created_at')
    try:
        age_days = ((today or datetime.now()) - datetime.fromisoformat(str(minted))).days
    except (TypeError, ValueError):
        return True, '历史报告缺少可解析的生成时间'
    if age_days >= stale_days:
        return True, '报告已 {} 天未更新'.format(age_days)
    return False, '报告仍新鲜（{} 天）'.format(age_days)
