"""Conservative OOS research gate; evidence flags are explicit attestations."""
from core.oos_comparison import paired_block_bootstrap
from datetime import timedelta
import pandas as pd


def compare_candidate(strategy_daily, baseline_daily, dates, *, execution_verified,
                      point_in_time_verified, is_trading_day=None, min_days=60, seed=0,
                      oos_start=None, oos_end=None):
    """Compare aligned cost-inclusive daily returns, never select a model here.

    False or unknown evidence cannot pass. A positive paired confidence bound is
    necessary but not sufficient for production; annual/regime and live reviews
    remain separate acceptance requirements.
    """
    dates = list(dates)
    reasons = []
    if execution_verified is not True:
        reasons.append('成交及成本口径未核验')
    if point_in_time_verified is not True:
        reasons.append('时点数据或样本隔离未核验')
    if not callable(is_trading_day):
        reasons.append('交易日历覆盖未核验')
    try:
        start, end = pd.Timestamp(oos_start), pd.Timestamp(oos_end)
        if (pd.isna(start) or pd.isna(end) or start.tzinfo is not None or end.tzinfo is not None
                or start != start.normalize() or end != end.normalize() or start > end):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        start = end = None
        reasons.append('缺少有效的样本外起止交易日声明')
    if len(strategy_daily) < min_days:
        reasons.append('样本外交易日不足')
        return {'passed': False, 'reasons': reasons, 'comparison': None}
    result = paired_block_bootstrap(strategy_daily, baseline_daily, dates, seed=seed)
    if start is not None:
        actual = [pd.Timestamp(value).date() for value in dates]
        if actual[0] != start.date() or actual[-1] != end.date():
            reasons.append('日收益序列未覆盖声明的样本外起止日期')
    if callable(is_trading_day):
        days = {pd.Timestamp(value).date() for value in dates}
        cursor = min(days)
        while cursor <= max(days):
            trading = is_trading_day(cursor)
            if ((trading is not True and trading is not False) or
                    (trading is True and cursor not in days) or (trading is False and cursor in days)):
                reasons.append('交易日历未知或日收益序列缺失')
                break
            cursor += timedelta(days=1)
    if result['ci_low'] <= 0:
        reasons.append('相对基准的日净收益差置信区间未完全高于零')
    if sum(strategy_daily) / len(strategy_daily) <= 0:
        reasons.append('日净收益期望非正')
    return {'passed': not reasons, 'reasons': reasons, 'comparison': result}
