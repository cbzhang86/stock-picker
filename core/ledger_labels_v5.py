"""Make research labels only from fully closed lots in one execution ledger."""
from decimal import Decimal

from core.exit_attribution_v5 import exit_attribution


def closed_lot_labels(ledger, is_trading_day):
    """Return cost-inclusive lot returns, with real replay availability times.

    These labels inherit the ledger's assumptions and are not proof of actual
    execution. Partially open lots are excluded, not assigned zero returns.
    """
    from core.t1_exit_audit_v5 import audit_closed_lot_exits
    exit_attribution(ledger)
    audit = audit_closed_lot_exits(ledger, is_trading_day)
    buys = {}
    for order in ledger.orders.values():
        if order.side != 'buy':
            continue
        for fill in order.fills:
            key = (order.code, fill['time'], fill['quantity'], fill.get('event_sequence'))
            buys.setdefault(key, []).append(order)
    labels = []
    for lot, timing in zip(ledger.closed_lots, audit['closed_lots']):
        key = (lot['code'], lot['entry_time'], lot['quantity'], lot.get('entry_fill_event_sequence'))
        candidates = buys.get(key, [])
        if len(candidates) != 1:
            raise ValueError('无法唯一追溯买入成交对应的信号')
        order = candidates[0]
        cost, pnl = Decimal(str(lot['cost'])), Decimal(str(lot['net_pnl']))
        if not cost.is_finite() or cost <= 0 or not pnl.is_finite():
            raise ValueError('成交批次成本或收益无效')
        if order.signal_time > lot['entry_time'] or lot['exit_time'] <= lot['entry_time']:
            raise ValueError('信号、成交或退出时间无效')
        labels.append({'code': lot['code'], 'order_id': order.order_id,
                       'signal_time': order.signal_time, 'entry_time': lot['entry_time'],
                       'label_end': lot['exit_time'], 'label_available_at': lot['exit_time'],
                       'net_return': float(pnl / cost), 'exit_status': timing['status'],
                       'exit_sessions': timing['trading_sessions'], 'label_source': 'research_ledger'})
    unfilled = sum(1 for order in ledger.orders.values() if order.side == 'buy' and not order.fills)
    return {'labels': labels, 'open_lots_excluded': audit['open_lots'],
            'unfilled_buy_orders_excluded': unfilled}


def buy_order_cohort(ledger, is_trading_day):
    """Describe every submitted buy order without inventing unfilled returns.

    Closed order returns aggregate entry lots by actual cost, including fees.
    A partially filled order only gets a return once its remaining quantity is
    canceled or the same-day order has expired, and all filled lots are closed.
    This is an order cohort, not proof that all recommendations became orders.
    The snapshot inherits the simulated ledger's execution assumptions.
    """
    from datetime import time
    result = closed_lot_labels(ledger, is_trading_day)
    grouped = {}
    for label, lot in zip(result['labels'], ledger.closed_lots):
        grouped.setdefault(label['order_id'], []).append((label, lot))
    rows = []
    for order in sorted(ledger.orders.values(), key=lambda item: (item.submitted_at, item.order_id)):
        if order.side != 'buy':
            continue
        filled = sum(fill['quantity'] for fill in order.fills)
        closed = grouped.get(order.order_id, [])
        closed_qty = sum(lot['quantity'] for _, lot in closed)
        if closed_qty > filled:
            raise ValueError('已平仓数量超过买入成交数量')
        terminal = (order.remaining == 0 or order.canceled_at is not None or bool(order.rejected_reason) or
                    (ledger._last_event is not None and
                     (ledger._last_event.date() > order.submitted_at.date() or
                      (ledger._last_event.date() == order.submitted_at.date() and ledger._last_event.time() >= time(15)))))
        complete = filled > 0 and closed_qty == filled and terminal
        cost = sum((Decimal(str(lot['cost'])) for _, lot in closed), Decimal('0'))
        pnl = sum((Decimal(str(lot['net_pnl'])) for _, lot in closed), Decimal('0'))
        if complete and cost <= 0:
            raise ValueError('已平仓订单成本无效')
        status = ('rejected' if order.rejected_reason else 'unfilled' if not filled else
                  'closed' if complete and not order.remaining else
                  'partially_filled_closed' if complete else 'open')
        rows.append({'order_id': order.order_id, 'code': order.code, 'signal_time': order.signal_time,
                     'submitted_quantity': order.quantity, 'filled_quantity': filled,
                     'unfilled_quantity': order.remaining, 'closed_quantity': closed_qty,
                     'open_quantity': filled - closed_qty,
                     'status': status, 'order_terminal': terminal,
                     'label_end': max((label['label_end'] for label, _ in closed), default=None) if complete else None,
                     'label_available_at': max((label['label_available_at'] for label, _ in closed), default=None) if complete else None,
                     'net_return': float(pnl / cost) if complete else None,
                     'label_source': 'research_ledger'})
    return rows
