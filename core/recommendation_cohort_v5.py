"""Reconcile declared research signals with the simulated buy-order cohort."""
from datetime import datetime

from core.ledger_labels_v5 import buy_order_cohort


def reconcile_signals(signals, ledger, is_trading_day):
    """Retain signals without an order and attach only traceable order outcomes.

    Each (code, signal_time) must identify at most one signal and one order.
    The caller supplies the actual point-in-time signal list and its features;
    this function cannot prove that list complete or establish real fills.
    """
    signals = list(signals)
    indexed = {}
    for signal in signals:
        if not isinstance(signal, dict):
            raise ValueError('信号记录无效')
        code, at = signal.get('code'), signal.get('signal_time')
        if (not isinstance(code, str) or not code or not isinstance(at, datetime) or at.tzinfo is not None):
            raise ValueError('信号代码或时间无效')
        key = (code, at)
        if key in indexed:
            raise ValueError('信号代码和时间必须唯一')
        indexed[key] = dict(signal)
    orders = {}
    for row in buy_order_cohort(ledger, is_trading_day):
        key = (row['code'], row['signal_time'])
        if key not in indexed or key in orders:
            raise ValueError('买单无法唯一对应声明的信号')
        orders[key] = row
    outcomes = {'order_id', 'submitted_quantity', 'filled_quantity', 'unfilled_quantity',
                'closed_quantity', 'open_quantity', 'status', 'order_terminal', 'label_end',
                'label_available_at', 'net_return', 'label_source'}
    result = []
    for key, signal in indexed.items():
        if outcomes & signal.keys():
            raise ValueError('信号不得覆盖订单和收益字段')
        if key in orders:
            result.append({**signal, **orders[key]})
        else:
            result.append({**signal, 'order_id': None, 'submitted_quantity': 0, 'filled_quantity': 0,
                           'unfilled_quantity': 0, 'closed_quantity': 0, 'open_quantity': 0,
                           'status': 'not_submitted', 'order_terminal': None, 'label_end': None,
                           'label_available_at': None, 'net_return': None,
                           'label_source': 'research_ledger'})
    return result


def recommendation_execution_summary(signals, ledger, is_trading_day):
    """Count conversion using declared signals as denominator, not orders.

    Results describe only supplied signals and simulated execution. A signal
    with any buy fill is counted once, regardless of filled share quantity.
    """
    rows = reconcile_signals(signals, ledger, is_trading_day)
    total = len(rows)
    submitted = sum(row['order_id'] is not None for row in rows)
    any_fill = sum(row['filled_quantity'] > 0 for row in rows)
    fully_closed = sum(row['status'] in ('closed', 'partially_filled_closed') for row in rows)
    return {'signals': total, 'orders_submitted': submitted,
            'not_submitted': total - submitted,
            'rejected': sum(row['status'] == 'rejected' for row in rows),
            'signals_with_buy_fill': any_fill,
            'signals_with_open_position': sum(row['open_quantity'] > 0 for row in rows),
            'signals_fully_closed': fully_closed,
            'submission_rate': submitted / total if total else None,
            'buy_fill_signal_rate': any_fill / total if total else None}
