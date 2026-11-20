"""Untrained cross-sectional equal-weight rank baseline for research only."""
import numpy as np
import pandas as pd


def score_equal_weight(panel, directions):
    """Rank each declared factor at the same signal instant and average ranks.

    `directions` is a frozen mapping from factor to +1 or -1. Rows missing any
    selected factor receive no score. This function returns scores, not orders
    or returns, and makes no claim about source or universe completeness.
    """
    reserved = {'code', 'signal_time', 'feature_available_at', 'label_end', 'label_available_at', 'net_return'}
    if (not isinstance(panel, pd.DataFrame) or panel.empty or not isinstance(directions, dict) or
            not directions or set(directions) & reserved or
            any(isinstance(v, bool) or v not in (-1, 1) for v in directions.values()) or
            not {'code', 'signal_time', 'feature_available_at', *directions} <= set(panel.columns)):
        raise ValueError('等权模型的因子或方向无效')
    frame = panel.copy()
    frame['signal_time'] = pd.to_datetime(frame['signal_time'], errors='coerce')
    frame['feature_available_at'] = pd.to_datetime(frame['feature_available_at'], errors='coerce')
    if (frame[['signal_time', 'feature_available_at']].isna().any().any() or frame['code'].isna().any() or
            (frame['feature_available_at'] > frame['signal_time']).any() or
            frame.duplicated(['signal_time', 'code']).any() or not frame.index.is_unique):
        raise ValueError('信号时点、因子可用时间或证券唯一性无效')
    factors = list(directions)
    values = frame[factors].apply(pd.to_numeric, errors='coerce').replace([np.inf, -np.inf], np.nan)
    complete = values.notna().all(axis=1)
    output = pd.Series(np.nan, index=frame.index, dtype=float, name='equal_weight_score')
    for _, group in frame.loc[complete].groupby('signal_time', sort=True):
        if len(group) < 2:
            continue
        score = pd.DataFrame(index=group.index)
        for factor, direction in directions.items():
            score[factor] = (values.loc[group.index, factor] * direction).rank(method='average', pct=True)
        output.loc[group.index] = score.mean(axis=1)
    return output
