"""Point-in-time factor diagnostics and paired ledger ablation research.

These statistics describe the supplied sample and do not establish alpha or
production readiness. Labels must themselves be built from executable fills.
"""
import math
from datetime import timedelta
import numpy as np
import pandas as pd

from core.oos_comparison import paired_block_bootstrap
from core.ledger_metrics import performance_from_ledger


def factor_diagnostics(panel, features, *, as_of, min_cross_section=5):
    """Daily cross-sectional rank IC and rank correlations.

    IC is Spearman correlation of factor and net-return label within each
    decision date. ICIR is mean daily IC divided by sample standard deviation;
    it is not annualized. A supplied day's entire cohort is excluded if any
    label is unavailable or missing; missing factor values are pairwise.
    The caller must include open/unfilled cohort members for this check to
    detect them: a closed-trades-only panel cannot prove completeness.
    """
    required = {'code', 'signal_time', 'feature_available_at', 'label_end', 'label_available_at', 'net_return'}
    if (not isinstance(panel, pd.DataFrame) or panel.empty or not features or
            len(set(features)) != len(features) or set(features) & required or
            not required.union(features) <= set(panel.columns) or min_cross_section < 3):
        raise ValueError('因子面板字段或最小横截面无效')
    df = panel.copy()
    analysis_at = pd.Timestamp(as_of)
    if pd.isna(analysis_at) or analysis_at.tzinfo is not None:
        raise ValueError('需要有效的无时区分析截止时间')
    for column in ('signal_time', 'feature_available_at', 'label_end', 'label_available_at'):
        converted = pd.to_datetime(df[column], errors='coerce')
        if (df[column].notna() & converted.isna()).any():
            raise ValueError('因子或标签时间格式无效')
        df[column] = converted
    labels_missing = df['label_end'].isna() & df['label_available_at'].isna()
    numeric_return = pd.to_numeric(df['net_return'], errors='coerce').replace([np.inf, -np.inf], np.nan)
    if (df[['signal_time', 'feature_available_at']].isna().any().any() or
            (df['label_end'].isna() != df['label_available_at'].isna()).any() or
            (labels_missing & numeric_return.notna()).any() or
            (df['feature_available_at'] > df['signal_time']).any() or
            (df['label_end'] <= df['signal_time']).any() or
            (df['label_available_at'] < df['label_end']).any() or df['code'].isna().any()):
        raise ValueError('因子或标签的时点不可验证')
    df['day'] = df['signal_time'].dt.normalize()
    if df.duplicated(['day', 'code']).any():
        raise ValueError('同一交易日及证券存在重复样本')
    if (df.groupby('day')['signal_time'].nunique() != 1).any():
        raise ValueError('同一日横截面必须使用同一个决策时点')
    for col in list(features) + ['net_return']:
        df[col] = pd.to_numeric(df[col], errors='coerce').replace([np.inf, -np.inf], np.nan)
    unavailable = df['label_available_at'].isna() | (df['label_available_at'] > analysis_at) | df['net_return'].isna()
    unavailable_count = int(unavailable.sum())
    incomplete_days = set(df.loc[unavailable, 'day'])
    incomplete_rows = df['day'].isin(incomplete_days)
    mature_excluded = int((incomplete_rows & ~unavailable).sum())
    df = df.loc[~incomplete_rows].copy()
    if df.empty:
        raise ValueError('分析截止时没有完整成熟的横截面')
    ic_rows, correlation_rows = [], []
    for day, group in df.groupby('day', sort=True):
        for factor in features:
            valid = group[[factor, 'net_return']].dropna()
            ic = (valid[factor].corr(valid['net_return'], method='spearman')
                  if len(valid) >= min_cross_section else np.nan)
            ic_rows.append({'day': day, 'factor': factor, 'n': len(valid),
                            'rank_ic': float(ic) if pd.notna(ic) else None})
        for i, left in enumerate(features):
            for right in features[i + 1:]:
                valid = group[[left, right]].dropna()
                corr = valid[left].corr(valid[right], method='spearman') if len(valid) >= min_cross_section else np.nan
                correlation_rows.append({'day': day, 'left': left, 'right': right, 'n': len(valid),
                                         'rank_correlation': float(corr) if pd.notna(corr) else None})
    daily = pd.DataFrame(ic_rows)
    summaries = []
    for feature in features:
        values = pd.to_numeric(daily.loc[daily['factor'] == feature, 'rank_ic'], errors='coerce').dropna()
        std = float(values.std(ddof=1)) if len(values) >= 2 else float('nan')
        mean = float(values.mean()) if len(values) else None
        summaries.append({'factor': feature, 'valid_days': len(values), 'mean_rank_ic': mean,
                          'icir': mean / std if math.isfinite(std) and std > 1e-12 else None})
    return {'daily_ic': daily, 'summary': pd.DataFrame(summaries), 'unavailable_labels_excluded': unavailable_count,
            'incomplete_cohort_days_excluded': len(incomplete_days),
            'mature_labels_excluded_with_incomplete_cohort': mature_excluded,
            'daily_factor_correlations': pd.DataFrame(correlation_rows,
                columns=['day', 'left', 'right', 'n', 'rank_correlation'])}


def compare_ledger_ablation(full_ledger, ablated_ledger, *, full_metadata, ablated_metadata,
                            is_trading_day, block_length=5, samples=2000, seed=0):
    """Compare aligned net returns under matching declared data and costs.

    Matching metadata is necessary, but source authenticity and completeness
    still need independent review.
    """
    if not isinstance(full_metadata, dict) or not isinstance(ablated_metadata, dict):
        raise ValueError('消融实验缺少元数据')
    for key in ('data_source', 'data_hash', 'execution_model', 'cost_model', 'oos_start', 'oos_end'):
        if not full_metadata.get(key) or full_metadata.get(key) != ablated_metadata.get(key):
            raise ValueError(f'消融实验的 {key} 缺失或不一致')
    if full_ledger.initial_cash != ablated_ledger.initial_cash:
        raise ValueError('消融实验初始资金不一致')
    def series(ledger):
        if not ledger.marks:
            raise ValueError('账本没有每日净值')
        performance_from_ledger(ledger)
        dates = [mark['time'].date() for mark in ledger.marks]
        equity = np.asarray([ledger.initial_cash] + [m['equity'] for m in ledger.marks], dtype=float)
        if not np.isfinite(equity).all() or (equity <= 0).any():
            raise ValueError('账本净值无效')
        return dates, equity[1:] / equity[:-1] - 1
    full_dates, full_returns = series(full_ledger)
    ablated_dates, ablated_returns = series(ablated_ledger)
    if full_dates != ablated_dates:
        raise ValueError('消融实验的账本交易日未严格对齐')
    try:
        start, end = pd.Timestamp(full_metadata['oos_start']), pd.Timestamp(full_metadata['oos_end'])
        if (pd.isna(start) or pd.isna(end) or start.tzinfo is not None or end.tzinfo is not None or
                start != start.normalize() or end != end.normalize() or
                start.date() != full_dates[0] or end.date() != full_dates[-1]):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ValueError('消融实验未覆盖声明的样本外起止日期') from None
    observed = set(full_dates)
    day = full_dates[0]
    while day <= full_dates[-1]:
        trading = is_trading_day(day)
        if ((trading is not True and trading is not False) or
                (trading is True and day not in observed) or (trading is False and day in observed)):
            raise ValueError('交易日历未知或账本估值日期不完整')
        day += timedelta(days=1)
    return paired_block_bootstrap(full_returns, ablated_returns, full_dates,
                                  block_length=block_length, samples=samples, seed=seed)
