"""Predeclared, point-in-time market-state research baseline."""
import math
import pandas as pd

from core.data_quality_monitor import DataQualityMonitor


def market_regime(quotes, decision_time, *, snapshot_received_at, quote_source,
                  weak_breadth, strong_breadth, weak_median_pct, strong_median_pct, min_coverage=0.8):
    """Classify a contemporaneous market snapshot using frozen thresholds.

    Breadth is the fraction of strictly positive daily price changes; median
    change is in percentage points. Results are research observations, not a
    claim that any particular market-state rule improves returns.
    """
    bounds = (weak_breadth, strong_breadth, weak_median_pct, strong_median_pct, min_coverage)
    if (any(not math.isfinite(x) for x in bounds) or not 0 <= weak_breadth < strong_breadth <= 1 or
            weak_median_pct >= strong_median_pct or not 0 < min_coverage <= 1):
        raise ValueError('市场状态阈值无效')
    if quotes is None or 'pct_chg' not in quotes.columns:
        raise ValueError('缺少市场涨跌幅')
    decision, received = pd.Timestamp(decision_time), pd.Timestamp(snapshot_received_at)
    if (pd.isna(decision) or pd.isna(received) or decision.tzinfo is not None or received.tzinfo is not None or
            received > decision or received.date() != decision.date() or
            not isinstance(quote_source, str) or not quote_source.strip()):
        raise ValueError('市场快照接收时间或来源不可验证')
    fresh, reason = DataQualityMonitor.fresh_quotes(quotes, decision_time, min_coverage=min_coverage)
    if reason:
        raise ValueError(reason)
    quote_times = pd.to_datetime(fresh['quote_time'], format='%Y%m%d%H%M%S', errors='coerce')
    if (quote_times > received).any():
        raise ValueError('快照源时间晚于接收时间')
    changes = pd.to_numeric(fresh['pct_chg'], errors='coerce')
    changes = changes[changes.map(math.isfinite)]
    if len(changes) / quotes.attrs['expected_codes'] < min_coverage:
        raise ValueError('市场涨跌幅覆盖不足')
    breadth = float((changes > 0).mean())
    median = float(changes.median())
    state = ('weak' if breadth <= weak_breadth and median <= weak_median_pct else
             'strong' if breadth >= strong_breadth and median >= strong_median_pct else 'neutral')
    return {'regime': state, 'decision_time': decision,
            'breadth': breadth, 'median_pct': median, 'n': len(changes),
            'source': quote_source, 'available_at': received}
