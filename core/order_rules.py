"""Apply a dated, instrument-specific exchange/broker rule snapshot.

No board limit, price cage, order increment or suspension state is guessed.
The caller must obtain authoritative effective limits for a continuous-auction order.
"""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from core.ashare_session import continuous_session_end


@dataclass(frozen=True)
class RuleSnapshot:
    code: str
    observed_at: datetime
    source: str
    suspended: bool
    lower_price: Decimal
    upper_price: Decimal
    tick: Decimal
    minimum_quantity: int
    quantity_step: int
    sellable_quantity: int | None = None


def assess_limit_order(order, rules):
    """Return time-stamped evidence; missing/unknown rules never approve."""
    result = {'eligible': False, 'checked_at': order.submitted_at,
              'source': getattr(rules, 'source', '') or '',
              'order_id': order.order_id, 'code': order.code, 'side': order.side,
              'limit_price': str(order.limit_price), 'quantity': order.quantity}
    if (not isinstance(rules, RuleSnapshot) or rules.code != order.code or not rules.source or
            not isinstance(rules.observed_at, datetime) or not isinstance(order.submitted_at, datetime) or
            rules.observed_at.tzinfo is not None or order.submitted_at.tzinfo is not None or
            continuous_session_end(order.submitted_at) is None):
        return result
    if rules.observed_at > order.submitted_at or rules.observed_at.date() != order.submitted_at.date():
        return result
    if (order.submitted_at - rules.observed_at).total_seconds() > 5:
        return result
    result['checked_at'] = rules.observed_at
    try:
        price = Decimal(str(order.limit_price))
        lower, upper, tick = map(lambda x: Decimal(str(x)), (rules.lower_price, rules.upper_price, rules.tick))
        if (rules.suspended is not False or not all(x.is_finite() for x in (price, lower, upper, tick)) or
                lower <= 0 or upper < lower or tick <= 0 or not lower <= price <= upper or price % tick != 0):
            return result
        minimum, step, quantity = rules.minimum_quantity, rules.quantity_step, order.quantity
        if any(type(value) is not int or value <= 0 for value in (minimum, step, quantity)):
            return result
        ordinary = quantity >= minimum and quantity % step == 0
        sellable = rules.sellable_quantity
        if order.side == 'sell' and sellable is not None:
            if type(sellable) is not int or quantity > sellable:
                return result
            result['sellable_quantity'] = sellable
            remainder = sellable % step
            sell_all_below_minimum = quantity == sellable and sellable < minimum
            whole_odd_lot = step == minimum and remainder > 0 and quantity % step == remainder
            ordinary = ordinary or sell_all_below_minimum or whole_odd_lot
        if not ordinary:
            return result
    except (TypeError, ValueError, ArithmeticError):
        return result
    result['eligible'] = True
    return result
