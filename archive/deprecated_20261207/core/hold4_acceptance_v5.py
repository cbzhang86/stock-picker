# -*- coding: utf-8 -*-
"""尾盘产品口径的样本外验收（hold4 + 时点可用因子）。

为什么需要这个模块
------------------
产品口径（docs/产品定义_20261206.md）：14:50 出 1 只票 → 当天 14:53-14:57 买入 →
第 4 个交易日收盘卖出。core.oos_validator.RET_HOLD4D 就是这个窗口的净收益列。

在它之前，仓库里没有任何一条门禁按"真实持有期"验收选股规格：
evaluate_all.py 只查因子 IC（ret_hold1d），DSR/PBO 与漂移监控都只发 WARN，
research_gate.compare_candidate 则从未接过日线因子规格。

本模块只回答一个问题：候选权重规格在可成交宇宙里，扣全部成本后，
是否显著赢过同日全池等权。它不选模型、不写权重、不放行生产——
只产出可复算的证据，最终放行仍由 research_gate 的 CI 下界 + 人工复核决定。

为什么只用 K 线因子（PROXY_KEYS）
--------------------------------
面板里的快照因子无法通过时点检验：hot_theme 只有 2 个取值（来自事后回填的
hot_stocks 表，2026-09-17 才补写），valuation_fundamental 恒为 50，
capital_flow 非空率 0.39% 且只覆盖 2026-06 之后。用它们算出的 CI 是前视偏差，
不是证据。故本模块只收 K 线自算因子，并因此不包含生产权重里 0.55 的 hot_theme
——这正是本验收与生产权重表的已知差异，报告里必须显式声明。
"""
from __future__ import annotations

import json
import math
import os
from datetime import datetime

import numpy as np
import pandas as pd

from core.oos_validator import OOSValidator, RET_HOLD4D
from core.research_gate import compare_candidate
from core.trading_calendar import is_trading_day_readonly

#: 时点可用（纯 K 线自算）的权重键；顺序即固定顺序
PROXY_KEYS = ('liq_dev', 'reversal_20d', 'vol_dev', 'volatility',
              'momentum', 'technical', 'volume_price')
SPEC_NAME = 'pit_safe_v1'
DEFAULT_TOP_N = 1
DEFAULT_MIN_DAYS = 60
#: 生产权重里被本验收排除的键（报告须声明）
EXCLUDED_PRODUCTION_KEYS = ('hot_theme', 'dragon_tiger', 'capital_flow')
REPORT_PREFIX = 'hold4_acceptance_'
STALE_DAYS = 14
RERUN_MIN_NEW_DAYS = 20
UNIVERSE_NOTE = 'tradable_mask（非 ST 代理 / 非收盘封板 / 非次日一字板开盘）'
FENCE = chr(96) * 3


def normalize_weights(weights, keys=PROXY_KEYS):
    """只保留 keys 里非零、有限、正的权重，并重新归一。

    缺失键与负权重一律丢弃（本模块不做"负权重取反"，那是另一个研究问题）。
    """
    picked = {}
    for key in keys:
        try:
            value = float((weights or {}).get(key, 0.0) or 0.0)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and value > 0:
            picked[key] = value
    total = sum(picked.values())
    if total <= 0:
        raise ValueError('候选权重在时点可用因子上全为零')
    return {key: value / total for key, value in picked.items()}


def score_panel(panel, weights, keys=PROXY_KEYS):
    """按归一权重算逐行分数；因子缺失时按剩余权重重新归一（不用中性值填充）。"""
    weights = normalize_weights(weights, keys)
    numerator = np.zeros(len(panel), dtype='float64')
    denominator = np.zeros(len(panel), dtype='float64')
    for key in weights:
        values = pd.to_numeric(panel[key], errors='coerce').to_numpy(dtype='float64')
        present = np.isfinite(values)
        numerator = numerator + np.where(present, values, 0.0) * weights[key]
        denominator = denominator + np.where(present, weights[key], 0.0)
    return np.where(denominator > 0, numerator / np.maximum(denominator, 1e-12), np.nan)


def tradable_frame(panel, scores=None, ret_col=RET_HOLD4D):
    """可成交宇宙 + 有效持有期收益 + 分数，返回 [code, date, ret, score]。"""
    for column in ('code', 'date', ret_col):
        if column not in panel.columns:
            raise ValueError('面板缺少列 ' + str(column))
    returns = pd.to_numeric(panel[ret_col], errors='coerce').to_numpy(dtype='float64')
    tradable = OOSValidator.tradable_mask(panel).to_numpy(dtype=bool)
    if scores is None:
        keep = tradable & np.isfinite(returns)
        return pd.DataFrame({
            'code': panel['code'].to_numpy()[keep],
            'date': pd.to_datetime(panel['date'].to_numpy()[keep]),
            'ret': returns[keep],
        })
    scores = np.asarray(scores, dtype='float64')
    if scores.shape != returns.shape:
        raise ValueError('分数与面板长度不一致')
    keep = tradable & np.isfinite(returns) & np.isfinite(scores)
    frame = pd.DataFrame({
        'code': panel['code'].to_numpy()[keep],
        'date': pd.to_datetime(panel['date'].to_numpy()[keep]),
        'ret': returns[keep],
        'score': scores[keep],
    })
    if frame.empty:
        raise ValueError('可成交宇宙没有可用的候选样本')
    return frame


def daily_series(panel, weights, *, keys=PROXY_KEYS, top_n=DEFAULT_TOP_N,
                 ret_col=RET_HOLD4D):
    """返回 (策略日收益 Series, 全池等权日收益 Series)，单位=百分点，已含全部成本。"""
    if not isinstance(top_n, int) or isinstance(top_n, bool) or top_n < 1:
        raise ValueError('top_n 必须是正整数')
    scores = score_panel(panel, weights, keys)
    frame = tradable_frame(panel, scores=scores, ret_col=ret_col)
    ordered = frame.sort_values(['date', 'score', 'code'],
                                ascending=[True, False, True], kind='mergesort')
    picked = ordered.groupby('date', sort=True).head(top_n)
    strategy = picked.groupby('date', sort=True)['ret'].mean()
    baseline = frame.groupby('date', sort=True)['ret'].mean()
    return strategy, baseline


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
    out = {}
    for year, chunk in frame.groupby(frame.index.year):
        out[str(int(year))] = summarize(chunk)
    return out


def evaluate_hold4_acceptance(panel, *, weights=None, keys=PROXY_KEYS,
                              top_n=DEFAULT_TOP_N, min_days=DEFAULT_MIN_DAYS,
                              seed=0, is_trading_day=None,
                              oos_start=None, oos_end=None):
    """在可成交宇宙上比较候选规格与全池等权，返回可落盘的证据字典。"""
    if weights is None:
        raise ValueError('必须显式给出候选权重（本模块不会隐式读取生产权重）')
    if is_trading_day is None:
        is_trading_day = is_trading_day_readonly
    normalized = normalize_weights(weights, keys)
    strategy, baseline = daily_series(panel, weights, keys=keys, top_n=top_n)
    common = strategy.index.intersection(baseline.index)
    strategy = strategy.reindex(common)
    baseline = baseline.reindex(common)
    dates = [value.strftime('%Y-%m-%d') for value in common]
    gate = compare_candidate(
        strategy.to_numpy(dtype='float64').tolist(),
        baseline.to_numpy(dtype='float64').tolist(),
        dates,
        execution_verified=True,
        point_in_time_verified=True,
        is_trading_day=is_trading_day,
        min_days=min_days,
        seed=seed,
        oos_start=oos_start or (dates[0] if dates else None),
        oos_end=oos_end or (dates[-1] if dates else None),
    )
    return {
        'version': 1,
        'created_at': datetime.now().isoformat(timespec='seconds'),
        'spec_name': SPEC_NAME,
        'spec_keys': list(normalized.keys()),
        'spec_weights': normalized,
        'excluded_production_keys': list(EXCLUDED_PRODUCTION_KEYS),
        'top_n': top_n,
        'universe': UNIVERSE_NOTE,
        'ret_col': RET_HOLD4D,
        'oos_start': dates[0] if dates else None,
        'oos_end': dates[-1] if dates else None,
        'observations': len(dates),
        'strategy': summarize(strategy),
        'baseline': summarize(baseline),
        'by_year': by_year(strategy),
        'baseline_by_year': by_year(baseline),
        'gate': gate,
    }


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


def render_markdown(report):
    """把证据字典渲染成 Markdown（字段与 JSON 一一对应）。"""
    gate = report.get('gate') or {}
    comparison = gate.get('comparison') or {}
    strategy = report.get('strategy') or {}
    baseline = report.get('baseline') or {}
    lines = [
        '# 尾盘产品口径样本外验收（{}，hold4）'.format(report.get('spec_name')),
        '',
        '- 生成时间：{}'.format(report.get('created_at')),
        '- 样本外区间：{} → {}（{} 个交易日）'.format(
            report.get('oos_start'), report.get('oos_end'), report.get('observations')),
        '- 宇宙：{}'.format(report.get('universe')),
        '- 收益列：{}（T+1 开盘买 → 第 4 个交易日收盘卖，已扣佣金/滑点/印花税/过户费）'.format(
            report.get('ret_col')),
        '- 取票：每日按分数取 top{} 等权；基准 = 同日全池等权'.format(report.get('top_n')),
        '- 权重（重新归一后）：{}'.format(
            json.dumps(report.get('spec_weights'), ensure_ascii=False, sort_keys=True)),
        '- 已知差异：生产权重里的 {} 在面板中无法通过时点检验（事后回填/恒值），'
        '本验收不含它们'.format('、'.join(report.get('excluded_production_keys') or [])),
        '',
        '## 结论',
        '',
        '- 门禁：**{}**'.format('通过' if gate.get('passed') else '未通过'),
        '- 策略日均：{}（t={}，胜率 {:.1f}%，n={}）'.format(
            _fmt_pct(strategy.get('mean_daily_pct')), _fmt_t(strategy.get('t_stat')),
            100 * (strategy.get('win_rate') or 0), strategy.get('n_days')),
        '- 基准日均：{}'.format(_fmt_pct(baseline.get('mean_daily_pct'))),
        '- 日均超额：{}，95% CI = [{}, {}]（block={}，samples={}）'.format(
            _fmt_pct(comparison.get('mean_daily_difference')),
            _fmt_pct(comparison.get('ci_low')),
            _fmt_pct(comparison.get('ci_high')),
            comparison.get('block_length'), comparison.get('samples')),
    ]
    reasons = gate.get('reasons') or []
    if reasons:
        lines += ['', '### 未通过原因', ''] + ['- {}'.format(reason) for reason in reasons]
    lines += ['', '## 分年', '', '| 年度 | 交易日 | 策略日均 | 策略 t | 策略胜率 | 基准日均 | 超额 |',
              '|---|---|---|---|---|---|---|']
    for year, stats in (report.get('by_year') or {}).items():
        base = (report.get('baseline_by_year') or {}).get(year) or {}
        excess = (stats.get('mean_daily_pct') or 0) - (base.get('mean_daily_pct') or 0)
        lines.append('| {} | {} | {} | {} | {:.1f}% | {} | {} |'.format(
            year, stats.get('n_days'), _fmt_pct(stats.get('mean_daily_pct')),
            _fmt_t(stats.get('t_stat')), 100 * (stats.get('win_rate') or 0),
            _fmt_pct(base.get('mean_daily_pct')), _fmt_pct(excess)))
    lines += ['', '## 复算方式', '', FENCE,
              'python scripts/run_hold4_acceptance.py --start <起> --end <止>', FENCE, '',
              '> 本报告只是证据，不是生产放行。放行还需分年度/分市场状态复核、'
              '多重检验审阅与人工批准。']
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
    """取目录中最新的验收报告（按 mtime，与仓库其余工具口径一致）。"""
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


def should_rerun(report, today=None, drift_verdict=None, stale_days=STALE_DAYS):
    """自我迭代的触发条件：没有报告、报告过期、或漂移监控告警。"""
    if not report:
        return True, '没有历史验收报告'
    minted = report.get('created_at')
    try:
        age_days = ((today or datetime.now())
                    - datetime.fromisoformat(str(minted))).days
    except (TypeError, ValueError):
        return True, '历史报告缺少可解析的生成时间'
    if age_days >= stale_days:
        return True, '报告已 {} 天未更新'.format(age_days)
    if drift_verdict in ('ALERT', 'WATCH'):
        return True, '漂移监控给出 {}'.format(drift_verdict)
    if drift_verdict == 'OK':
        return False, '报告 {} 天前生成，漂移正常'.format(age_days)
    return False, '报告 {} 天前生成，未触发重跑'.format(age_days)
