"""Conservative, explicitly supplied continuous-auction quote execution.

This function does not validate exchange price cages, board lots or suspensions.
The caller must provide a verified rule decision and a timestamped level-one
snapshot; absent those inputs there is no simulated fill.
"""
from decimal import Decimal
from core.ashare_session import continuous_session_end


def execute_from_quote(ledger, order_id, quote, fee, *, rule_evidence=None, max_quote_age_seconds=5, observe=None):
    order = ledger.orders[order_id]
    if order.rejected_reason or order.canceled_at is not None or continuous_session_end(order.submitted_at) is None:
        return 0
    if not isinstance(rule_evidence, dict) or rule_evidence.get('eligible') is not True:
        return 0
    if (rule_evidence.get('order_id') != order.order_id or
            rule_evidence.get('code') != order.code or rule_evidence.get('side') != order.side or
            rule_evidence.get('limit_price') != str(order.limit_price) or
            rule_evidence.get('quantity') != order.quantity):
        return 0
    checked_at = rule_evidence.get('checked_at')
    source = rule_evidence.get('source')
    if checked_at is None or not source or checked_at > order.submitted_at or (order.submitted_at - checked_at).total_seconds() > 5:
        return 0
    quote_time = quote.get('time')
    at = quote.get('available_at')
    if quote.get('code') != order.code or quote_time is None or at is None or quote_time <= order.submitted_at or at <= order.submitted_at or at.date() != order.submitted_at.date():
        return 0
    age = (at - quote_time).total_seconds()
    if age < 0 or age > max_quote_age_seconds or quote_time.date() != at.date():
        return 0
    session_end = continuous_session_end(at)
    if session_end is None or continuous_session_end(quote_time) != session_end:
        return 0
    side = 'ask' if order.side == 'buy' else 'bid'
    try:
        price = Decimal(str(quote[side + '_price']))
        available = quote[side + '_shares']
        if (not price.is_finite() or price < 0 or isinstance(available, bool) or not isinstance(available, int) or
                available < 0 or (price == 0 and available > 0)):
            return 0
        quote_source = quote.get('source')
        has_source = isinstance(quote_source, str) and bool(quote_source.strip())
        normalized = quote.get('depth_unit') == 'shares'
        if observe is not None and has_source and normalized:
            observe(order_id, {'quote_time': quote_time, 'quote_available_at': at, 'quote_source': quote_source,
                               'quote_depth_unit': 'shares', 'displayed_shares': available,
                               'displayed_price': price, 'rule_source': str(source),
                               'rule_checked_at': checked_at})
        if available == 0:
            return 0
        if order.side == 'buy' and price > Decimal(str(order.limit_price)):
            return 0
        if order.side == 'sell' and price < Decimal(str(order.limit_price)):
            return 0
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return 0
    key = (order.code, quote_time, side)
    quantity = min(order.remaining, available - ledger._consumed_quotes.get(key, 0))
    if quantity <= 0:
        return 0
    components = fee.preview(quantity, price) if hasattr(fee, 'preview') else None
    actual_fee = components['total'] if components is not None else (fee(quantity, price) if callable(fee) else fee)
    ledger.fill(order_id, at, price, quantity, actual_fee)
    if components is not None:
        fee.charge(quantity, price)
        ledger.orders[order_id].fills[-1]['fee_components'] = components
    fill = ledger.orders[order_id].fills[-1]
    fill.update({'quote_time': quote_time,
        'quote_available_at': at, 'displayed_shares': available,
        'rule_checked_at': checked_at, 'rule_source': str(source)})
    if has_source:
        fill['quote_source'] = quote_source
    if normalized:
        fill['quote_depth_unit'] = 'shares'
    ledger._consumed_quotes[key] = ledger._consumed_quotes.get(key, 0) + quantity
    return quantity
