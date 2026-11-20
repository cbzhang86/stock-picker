"""Equity-curve statistics for the V5 research ledger.

Input values must include the initial equity and one mark per trading day,
including days without transactions. No missing marks are fabricated.
"""
import math
import statistics
from datetime import timedelta
from decimal import Decimal


def equity_metrics(equity, annual_risk_free=0.0, tail_probability=0.05):
    values = [float(x) for x in equity]
    if len(values) < 2 or any(not math.isfinite(v) or v <= 0 for v in values):
        raise ValueError('净值需包含初始值和至少一个有效交易日')
    if not 0 < tail_probability <= 1 or not math.isfinite(annual_risk_free) or annual_risk_free <= -1:
        raise ValueError('无效置信水平或无风险利率')
    returns = [b / a - 1 for a, b in zip(values, values[1:])]
    peak = values[0]
    drawdown = 0.0
    for value in values:
        peak = max(peak, value)
        drawdown = max(drawdown, 1 - value / peak)
    annual_return = (values[-1] / values[0]) ** (252 / len(returns)) - 1
    rf_daily = (1 + annual_risk_free) ** (1 / 252) - 1
    std = statistics.stdev(returns) if len(returns) > 1 else 0.0
    tail = sorted(returns)[:max(1, math.ceil(len(returns) * tail_probability))]
    return {'total_return': values[-1] / values[0] - 1,
            'annual_return': annual_return, 'max_drawdown': drawdown,
            'sharpe': ((statistics.mean(returns) - rf_daily) / std * math.sqrt(252)) if std else None,
            'calmar': annual_return / drawdown if drawdown else None,
            'cvar_return': statistics.mean(tail), 'tail_probability': tail_probability,
            'trading_days': len(returns)}


def closed_lot_metrics(ledger):
    """Net metrics for fully closed buy-fill lots; excludes open positions."""
    pnl = [float(lot['net_pnl']) for lot in ledger.closed_lots]
    if not pnl:
        return {'closed_lots': 0, 'win_rate': None, 'profit_factor': None, 'payoff_ratio': None,
                'mean_closed_lot_net_return': None}
    costs = [float(lot['cost']) for lot in ledger.closed_lots]
    if any(not math.isfinite(value) or value <= 0 for value in costs) or any(not math.isfinite(value) for value in pnl):
        raise ValueError('平仓批次成本或收益无效')
    wins = [v for v in pnl if v > 0]
    losses = [v for v in pnl if v < 0]
    loss_sum = -sum(losses)
    return {'closed_lots': len(pnl), 'win_rate': len(wins) / len(pnl),
            'profit_factor': sum(wins) / loss_sum if loss_sum else None,
            'payoff_ratio': statistics.mean(wins) / -statistics.mean(losses) if wins and losses else None,
            'mean_closed_lot_net_return': statistics.mean(p / c for p, c in zip(pnl, costs))}


def order_execution_metrics(ledger):
    """Side-specific quantity and order counts, including rejected orders.

    Quantity fill rate is total filled shares divided by submitted shares;
    these are order-level statistics, not a recommendation conversion rate.
    """
    result = {}
    for side in ('buy', 'sell'):
        orders = [order for order in ledger.orders.values() if order.side == side]
        submitted = sum(order.quantity for order in orders)
        filled = sum(fill['quantity'] for order in orders for fill in order.fills)
        result[side] = {'orders': len(orders), 'submitted_shares': submitted,
                        'filled_shares': filled, 'unfilled_shares': submitted - filled,
                        'quantity_fill_rate': filled / submitted if submitted else None,
                        'no_fill_orders': sum(not order.fills for order in orders),
                        'partial_fill_orders': sum(bool(order.fills) and order.remaining > 0 for order in orders),
                        'fully_filled_orders': sum(order.remaining == 0 for order in orders),
                        'rejected_orders': sum(bool(order.rejected_reason) for order in orders)}
    return result


def audit_marked_equity(ledger):
    """Reconcile saved daily equity to cash flows, filled shares and recorded marks."""
    events = []
    for order in ledger.orders.values():
        direction = 1 if order.side == 'buy' else -1
        for fill in order.fills:
            shares = direction * fill['quantity']
            events.append((fill['time'], order.code, shares, -fill['price'] * shares - fill['fee']))
    events.extend((row['time'], row['code'], 0, row['total']) for row in ledger.cash_distributions)
    events.sort(key=lambda event: event[0])
    cash, positions, cursor = ledger.initial_cash, {}, 0
    for mark in ledger.marks:
        at = mark['time']
        while cursor < len(events) and events[cursor][0] <= at:
            _, code, quantity, cash_change = events[cursor]
            cash += cash_change
            positions[code] = positions.get(code, 0) + quantity
            cursor += 1
        held = {code: quantity for code, quantity in positions.items() if quantity > 0}
        prices = mark['prices']
        if held.keys() != prices.keys():
            raise ValueError(f'{at.date()} 估值证券与实际持仓不一致')
        value = cash
        for code, quantity in held.items():
            price = Decimal(str(prices[code]))
            if not price.is_finite() or price <= 0:
                raise ValueError(f'{at.date()} 存在无效的持仓估值价格')
            value += price * quantity
        if value != mark['equity']:
            raise ValueError(f'{at.date()} 组合净值与成交、现金及估值无法对账')
    if cursor != len(events) or cash != ledger.cash:
        raise ValueError('末次估值未覆盖全部资金事件或期末现金无法对账')


def performance_from_ledger(ledger):
    """Derive performance only from ledger marks and recorded executions."""
    if not ledger.marks:
        raise ValueError('没有逐日净值，无法计算组合绩效')
    dates = [mark['time'].date() for mark in ledger.marks]
    if dates != sorted(set(dates)) or not callable(ledger._is_trading_day):
        raise ValueError('净值日期重复、倒序或缺少交易日历')
    marks_by_date = {mark['time'].date(): mark['time'] for mark in ledger.marks}
    for order in ledger.orders.values():
        if order.submitted_at.date() < dates[0]:
            raise ValueError('首个估值之前的委托缺少对应交易日净值')
        times = [order.submitted_at] + [fill['time'] for fill in order.fills]
        if order.canceled_at is not None:
            times.append(order.canceled_at)
        if max(times) > ledger.marks[-1]['time']:
            raise ValueError('末次估值之后存在订单事件，绩效区间不完整')
        for event_time in times:
            mark_time = marks_by_date.get(event_time.date())
            if mark_time is None or event_time > mark_time:
                raise ValueError('订单事件晚于当日估值或缺少当日估值，绩效区间不完整')
    day = dates[0]
    observed = set(dates)
    distributions = getattr(ledger, 'cash_distributions', ())
    for distribution in distributions:
        at = distribution['time']
        if at.date() not in marks_by_date or at > marks_by_date[at.date()]:
            raise ValueError('现金分派缺少当日估值，绩效区间不完整')
    while day <= dates[-1]:
        trading = ledger._is_trading_day(day)
        if (trading is not True and trading is not False) or (trading is True) != (day in observed):
            raise ValueError('交易日历未知或逐日净值不完整')
        day += timedelta(days=1)
    equity = [ledger.initial_cash] + [mark['equity'] for mark in ledger.marks]
    stats = equity_metrics(equity)
    stats.update(closed_lot_metrics(ledger))
    submitted = sum(order.quantity for order in ledger.orders.values())
    filled = sum(fill['quantity'] for order in ledger.orders.values() for fill in order.fills)
    fees = sum((fill['fee'] for order in ledger.orders.values() for fill in order.fills), start=0)
    fills = [fill for order in ledger.orders.values() for fill in order.fills]
    slippage = sum((fill['slippage_cost'] for fill in fills), start=0) if fills and all(fill.get('slippage_cost') is not None for fill in fills) else None
    stats.update({'submitted_shares': submitted, 'filled_shares': filled,
                  'fill_rate': filled / submitted if submitted else None,
                  'execution_by_side': order_execution_metrics(ledger),
                  'rejected_orders': sum(bool(order.rejected_reason) for order in ledger.orders.values()),
                  'fees': float(fees),
                  'net_cash_distributions': float(sum(row['total'] for row in distributions)),
                  'slippage_cost': float(slippage) if slippage is not None else None,
                  'mark_dates': [mark['time'].date().isoformat() for mark in ledger.marks]})
    return stats
