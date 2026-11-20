"""Reconstruct auditable FIFO exit allocations from recorded research fills."""
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal


def exit_attribution(ledger):
    """Return recorded sell fills allocated to prior buy fills, FIFO.

    Partial sells retain their own order and reason. Unfilled sell orders are
    reported separately; no reason, price or fill is inferred for them.
    """
    events = []
    sequenced = {}
    legacy_keys = set()
    fill_keys = Counter()
    for order in ledger.orders.values():
        previous = -1
        for sequence, fill in enumerate(order.fills):
            at = fill['time']
            if not isinstance(at, datetime) or at.tzinfo is not None:
                raise ValueError('成交时间不可验证')
            event_sequence = fill.get('event_sequence')
            key = (at, order.code)
            fill_keys[key] += 1
            if event_sequence is None:
                legacy_keys.add(key)
            else:
                if type(event_sequence) is not int or event_sequence <= previous or event_sequence in sequenced:
                    raise ValueError('成交事件序号重复或无效')
                sequenced[event_sequence] = at
                previous = event_sequence
            events.append((at, order.code, order, sequence, fill))
    if any(fill_keys[key] > 1 for key in legacy_keys):
        raise ValueError('同证券同时间存在多笔成交，无法还原先后顺序')
    ordered_times = [sequenced[index] for index in sorted(sequenced)]
    if ordered_times != sorted(ordered_times):
        raise ValueError('成交事件序号与记录时点顺序不一致')
    distributions = getattr(ledger, 'cash_distributions', ())
    events.extend((row['time'], row['code'], None, None, row) for row in distributions)
    # Cash distributions precede same-day orders in the ledger. Unsequenced
    # legacy fills can only tie across independent securities.
    events.sort(key=lambda event: (event[0], event[2] is not None,
                                   event[4].get('event_sequence') or 0, event[1]))
    lots = defaultdict(list)
    allocations, reconstructed_closed = [], []
    for at, code, order, sequence, fill in events:
        if order is None:
            eligible = [lot for lot in lots[code] if lot['quantity'] > 0
                        and lot['entry_time'].date() <= fill['record_date']]
            quantity = sum(lot['quantity'] for lot in eligible)
            if quantity != fill['quantity'] or fill['total'] != fill['net_per_share'] * quantity:
                raise ValueError('重建的现金分派与账本不一致')
            for lot in eligible:
                lot['net_proceeds'] += fill['net_per_share'] * lot['quantity']
            continue
        qty, price, fee = fill['quantity'], Decimal(str(fill['price'])), Decimal(str(fill['fee']))
        if (isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0 or
                not price.is_finite() or price <= 0 or not fee.is_finite() or fee < 0):
            raise ValueError('成交数量、价格或费用无效')
        if order.side == 'buy':
            cost = price * qty + fee
            lots[code].append({'order_id': order.order_id, 'fill_sequence': sequence,
                               'entry_fill_event_sequence': fill.get('event_sequence'),
                               'entry_time': at, 'quantity': qty, 'initial_quantity': qty,
                               'cost': cost, 'initial_cost': cost, 'net_proceeds': Decimal('0')})
            continue
        if order.side != 'sell' or fee > price * qty:
            raise ValueError('卖出方向或费用无效')
        left = qty
        proceeds = price * qty - fee
        for lot in lots[code]:
            if lot['entry_time'].date() >= at.date() or not lot['quantity'] or not left:
                continue
            used = min(left, lot['quantity'])
            basis = lot['cost'] * Decimal(used) / Decimal(lot['quantity'])
            net = proceeds * Decimal(used) / Decimal(qty)
            lot['cost'] -= basis
            lot['quantity'] -= used
            lot['net_proceeds'] += net
            allocations.append({'code': code, 'buy_order_id': lot['order_id'],
                'buy_fill_sequence': lot['fill_sequence'], 'entry_time': lot['entry_time'],
                'sell_order_id': order.order_id, 'sell_fill_sequence': sequence,
                'exit_time': at, 'exit_price': price, 'quantity': used,
                'exit_reason': order.exit_reason or None, 'cost_basis': basis,
                'net_proceeds': net, 'net_pnl': net - basis})
            if not lot['quantity']:
                reconstructed_closed.append((code, lot['entry_time'], at, lot['initial_quantity'],
                    lot['initial_cost'], lot['net_proceeds'], lot['net_proceeds'] - lot['initial_cost'],
                    lot['entry_fill_event_sequence']))
            left -= used
        if left:
            raise ValueError('卖出成交无法对应足够的历史可卖持仓')
    actual_closed = [(lot['code'], lot['entry_time'], lot['exit_time'], lot['quantity'],
                      lot['cost'], lot['net_proceeds'], lot['net_pnl'], lot.get('entry_fill_event_sequence'))
                     for lot in ledger.closed_lots]
    if Counter(reconstructed_closed) != Counter(actual_closed):
        raise ValueError('重建的平仓记录与账本不一致')
    def open_positions(positions):
        keys = ('entry_time', 'quantity', 'initial_quantity', 'cost', 'initial_cost', 'net_proceeds',
                'entry_fill_event_sequence')
        return {code: rows for code, values in positions.items()
                if (rows := [tuple(lot.get(key) for key in keys) for lot in values if lot['quantity']])}

    if open_positions(lots) != open_positions(ledger.lots):
        raise ValueError('重建的持仓记录与账本不一致')
    unfilled = [{'order_id': order.order_id, 'code': order.code,
                 'remaining': order.remaining, 'exit_reason': order.exit_reason or None,
                 'canceled_at': order.canceled_at, 'rejected_reason': order.rejected_reason or None}
                for order in ledger.orders.values() if order.side == 'sell' and order.remaining > 0]
    return {'allocations': allocations, 'unfilled_sell_orders': unfilled, 'cash_distributions': list(distributions)}
