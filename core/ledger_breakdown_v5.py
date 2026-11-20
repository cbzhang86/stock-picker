"""Daily ledger returns grouped by year and point-in-time market regime."""
from datetime import datetime, timedelta
import math
import statistics
from core.ledger_metrics import performance_from_ledger


def ledger_return_breakdown(ledger, regime_records, *, is_trading_day):
    """Group every marked daily return; no missing or future regime is filled.

    Regime classification is externally supplied and must be frozen before
    that day's decision. Group averages are not independent trades and do not
    imply a continuous equity curve for a regime's nonconsecutive days. A
    close-to-close return also includes hours before the 14:50 classification,
    so these are descriptive groupings, not predictive regime attribution.
    """
    if not ledger.marks or not callable(is_trading_day):
        raise ValueError('需要逐日账本和可验证交易日历')
    performance_from_ledger(ledger)
    records = {}
    for row in regime_records:
        if not isinstance(row, dict):
            raise ValueError('市场状态记录无效')
        decision, available = row.get('decision_time'), row.get('available_at')
        if (not isinstance(decision, datetime) or not isinstance(available, datetime) or
                decision.tzinfo is not None or available.tzinfo is not None or
                available > decision or available.date() != decision.date() or
                not isinstance(row.get('regime'), str) or not row['regime'].strip() or
                not isinstance(row.get('source'), str) or not row['source'].strip() or
                decision.date() in records):
            raise ValueError('市场状态的来源、时点或唯一性无效')
        records[decision.date()] = row
    days = [m['time'].date() for m in ledger.marks]
    if days != sorted(days) or len(days) != len(set(days)) or set(days) != set(records):
        raise ValueError('每日估值与市场状态日期未一一对齐')
    if any(records[mark['time'].date()]['decision_time'] >= mark['time'] for mark in ledger.marks):
        raise ValueError('市场状态决策时间不得晚于或等于收盘估值')
    observed = set(days)
    day = days[0]
    while day <= days[-1]:
        trading = is_trading_day(day)
        if ((trading is not True and trading is not False) or
                (trading is True and day not in observed) or (trading is False and day in observed)):
            raise ValueError('交易日历未知或逐日估值不完整')
        day += timedelta(days=1)
    equity = [float(ledger.initial_cash)] + [float(m['equity']) for m in ledger.marks]
    if any(not math.isfinite(v) or v <= 0 for v in equity):
        raise ValueError('逐日净值无效')
    groups = {}
    for i, day in enumerate(days):
        ret = equity[i+1] / equity[i] - 1
        for key in (('year', str(day.year)), ('regime', records[day]['regime'])):
            groups.setdefault(key, []).append(ret)
    return [{'dimension': dimension, 'group': group, 'days': len(values),
             'mean_daily_net_return': statistics.mean(values),
             'positive_day_fraction': sum(x > 0 for x in values) / len(values),
             'daily_return_std': statistics.stdev(values) if len(values) > 1 else None}
            for (dimension, group), values in sorted(groups.items())]
