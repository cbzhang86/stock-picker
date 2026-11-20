"""Create research ledger orders from explicit, timestamped long signals."""
from datetime import datetime, time
from decimal import Decimal, InvalidOperation

from core.execution_ledger import Order
from core.ashare_session import continuous_session_end


def verified_signal_fields(signal, is_trading_day, max_quote_age_seconds=120):
    """Validate a declared tail-session observation and return its evidence fields."""
    if not isinstance(signal, dict):
        raise ValueError('信号记录无效')
    code = signal.get('code')
    decision = signal.get('signal_time')
    market_time, available = signal.get('quote_time'), signal.get('quote_available_at')
    timestamps = (decision, market_time, available)
    if (not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit() or
            not isinstance(signal.get('source'), str) or not signal['source'].strip() or
            any(not isinstance(x, datetime) or x.tzinfo is not None for x in timestamps) or
            not callable(is_trading_day) or is_trading_day(decision.date()) is not True or
            not time(14, 45) <= decision.time() < time(14, 57) or
            any(x.date() != decision.date() for x in timestamps) or
            not market_time <= available <= decision or
            max_quote_age_seconds <= 0 or (decision - market_time).total_seconds() > max_quote_age_seconds):
        raise ValueError('信号的来源、时间或证券无效')
    try:
        price = Decimal(str(signal['price']))
    except (KeyError, TypeError, InvalidOperation) as exc:
        raise ValueError('信号价格不可验证') from exc
    if not price.is_finite() or price <= 0:
        raise ValueError('信号价格无效')
    return {'code': code, 'signal_time': decision, 'price': price, 'quote_time': market_time,
            'quote_available_at': available, 'source': signal['source']}


def order_from_signal(signal, *, order_id, submitted_at, limit_price, quantity,
                      is_trading_day, max_quote_age_seconds=120):
    """Propose an order. Slippage uses the signal quote as its reference."""
    evidence = verified_signal_fields(signal, is_trading_day, max_quote_age_seconds)
    decision, market_time = evidence['signal_time'], evidence['quote_time']
    if (not isinstance(order_id, str) or not order_id.strip() or
            not isinstance(submitted_at, datetime) or submitted_at.tzinfo is not None or
            not decision <= submitted_at or submitted_at.date() != decision.date() or
            continuous_session_end(decision) != continuous_session_end(submitted_at) or
            (submitted_at - market_time).total_seconds() > max_quote_age_seconds or
            isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0):
        raise ValueError('委托编号、时间或数量无效')
    try:
        limit = Decimal(str(limit_price))
    except (TypeError, InvalidOperation) as exc:
        raise ValueError('委托价格不可验证') from exc
    if not limit.is_finite() or limit <= 0:
        raise ValueError('委托价格无效')
    price = evidence['price']
    return Order(order_id, evidence['code'], 'buy', decision, price, submitted_at, limit, quantity,
                 arrival_price=price, arrival_time=market_time)


def order_event_from_signal(signal, **kwargs):
    """Retain exact source and timestamps in the research event digest."""
    order = order_from_signal(signal, **kwargs)
    return {'type': 'order', 'time': order.submitted_at, 'order': order,
            'signal_evidence': dict(signal)}
