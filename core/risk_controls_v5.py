"""Pre-trade portfolio limits based on an execution ledger.

All inputs and limits are explicit; no risk thresholds are inferred from past
performance. Pending buy orders reserve their full unfilled limit notional.
"""
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class RiskLimits:
    max_positions: int
    max_single_fraction: Decimal
    max_total_fraction: Decimal
    max_daily_loss: Decimal
    max_drawdown: Decimal
    max_losing_days: int
    max_order_amount: Decimal


def check_buy(ledger, order, prices, *, limits, previous_equity, peak_equity,
              losing_days, estimated_fee, pending_fee_reserve, valuation_time):
    """Return rejection reasons; empty means only these limits passed."""
    if order.side != 'buy' or isinstance(order.quantity, bool) or not isinstance(order.quantity, int) or order.quantity <= 0:
        raise ValueError('仅支持正数量买单')
    age = (order.submitted_at - valuation_time).total_seconds()
    if not 0 <= age <= 120 or valuation_time.date() != order.submitted_at.date():
        raise ValueError('估值时间未知、未来或过期')
    d = lambda x: Decimal(str(x))
    fractions = [d(limits.max_single_fraction), d(limits.max_total_fraction),
                 d(limits.max_daily_loss), d(limits.max_drawdown)]
    amounts = [d(limits.max_order_amount), d(estimated_fee), d(pending_fee_reserve),
               d(previous_equity), d(peak_equity)]
    if (any(not x.is_finite() or not 0 <= x <= 1 for x in fractions) or
            any(not x.is_finite() for x in amounts) or
            limits.max_positions < 1 or limits.max_losing_days < 1 or
            d(limits.max_order_amount) <= 0 or d(estimated_fee) < 0 or d(pending_fee_reserve) < 0 or
            d(previous_equity) <= 0 or d(peak_equity) <= 0 or
            isinstance(losing_days, bool) or not isinstance(losing_days, int) or losing_days < 0):
        raise ValueError('风险限制或基准无效')
    equity = ledger.equity(prices)
    if equity <= 0:
        return ['净值非正']
    current = {code: sum(lot['quantity'] for lot in lots)
               for code, lots in ledger.lots.items()}
    current = {code: qty for code, qty in current.items() if qty}
    pending = [o for o in ledger.orders.values()
               if o.side == 'buy' and o.submitted_at.date() == order.submitted_at.date()
               and not o.rejected_reason and o.canceled_at is None and o.remaining > 0]
    reserved = sum((d(o.limit_price) * o.remaining for o in pending), Decimal('0'))
    held_value = sum((d(prices[code]) * qty for code, qty in current.items()), Decimal('0'))
    pending_same = sum((d(o.limit_price) * o.remaining for o in pending if o.code == order.code), Decimal('0'))
    proposed = d(order.limit_price) * order.quantity
    if not proposed.is_finite() or proposed <= 0:
        raise ValueError('委托金额无效')
    existing_same = d(prices[order.code]) * current[order.code] if order.code in current else Decimal('0')
    codes = set(current) | {o.code for o in pending} | {order.code}
    reasons = []
    if len(codes) > limits.max_positions:
        reasons.append('持仓数量超限')
    if proposed > d(limits.max_order_amount):
        reasons.append('单笔委托超限')
    if existing_same + pending_same + proposed > equity * fractions[0]:
        reasons.append('单票仓位超限')
    if held_value + reserved + proposed > equity * fractions[1]:
        reasons.append('总仓位超限')
    if reserved + proposed + d(estimated_fee) + d(pending_fee_reserve) > ledger.cash:
        reasons.append('可用现金不足')
    if equity < d(previous_equity) and (d(previous_equity) - equity) / d(previous_equity) >= fractions[2]:
        reasons.append('日亏损达到限制')
    if equity < d(peak_equity) and (d(peak_equity) - equity) / d(peak_equity) >= fractions[3]:
        reasons.append('回撤达到限制')
    if losing_days >= limits.max_losing_days:
        reasons.append('连续亏损天数达到限制')
    return reasons
