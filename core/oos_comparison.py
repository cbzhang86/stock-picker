"""Paired block-bootstrap comparison of aligned daily net returns."""
import math
import numpy as np
import pandas as pd


def paired_block_bootstrap(strategy, baseline, dates, block_length=5, samples=2000, seed=0):
    a = np.asarray(strategy, dtype=float)
    b = np.asarray(baseline, dtype=float)
    if a.ndim != 1 or b.ndim != 1 or len(a) != len(b) or len(a) < 20:
        raise ValueError('需要至少20个对齐的日收益样本')
    index = pd.DatetimeIndex(pd.to_datetime(dates, errors='coerce'))
    # Distinct timestamps within one session are not distinct daily returns.
    calendar_days = index.normalize()
    if (len(index) != len(a) or index.hasnans or calendar_days.has_duplicates or
            not index.is_monotonic_increasing):
        raise ValueError('需要唯一、递增且与收益对齐的日期')
    if not np.isfinite(a).all() or not np.isfinite(b).all():
        raise ValueError('收益包含缺失或非有限值')
    if not isinstance(block_length, int) or not 1 <= block_length <= len(a) or samples < 100:
        raise ValueError('无效块长或重采样次数')
    diff = a - b
    rng = np.random.default_rng(seed)
    n = len(diff)
    means = np.empty(samples)
    for i in range(samples):
        starts = rng.integers(0, n, size=math.ceil(n / block_length))
        indices = np.concatenate([(start + np.arange(block_length)) % n for start in starts])[:n]
        means[i] = diff[indices].mean()
    low, high = np.quantile(means, [0.025, 0.975])
    return {'mean_daily_difference': float(diff.mean()), 'ci_low': float(low),
            'ci_high': float(high), 'samples': samples, 'block_length': block_length,
            'observations': n, 'seed': seed}
