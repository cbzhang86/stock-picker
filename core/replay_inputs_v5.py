"""Translate recorded observations into research replay events.

The collector currently records depth units as unknown. Such data cannot be
used for simulated fills until an independently sourced unit is recorded.
"""
from datetime import datetime
from decimal import Decimal, InvalidOperation


def quote_event_from_observation(observation, orders):
    """Convert one timestamped observation with explicitly verified share depth.

    The caller supplies order-specific rule evidence; this adapter never
    certifies that evidence or upgrades unknown depth units.
    """
    if not isinstance(observation, dict) or observation.get('depth_unit') != 'shares':
        raise ValueError('盘口数量单位未核实为股')
    if not isinstance(orders, list):
        raise ValueError('回放委托必须显式提供')
    code = observation.get('code')
    if not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit():
        raise ValueError('证券代码必须为六位数字')
    source = observation.get('source')
    if not isinstance(source, str) or not source.strip():
        raise ValueError('报价来源缺失')
    try:
        source_time = datetime.strptime(str(observation['source_time']), '%Y%m%d%H%M%S')
        available = observation['received_at']
        if isinstance(available, str):
            available = datetime.fromisoformat(available)
        if (not isinstance(available, datetime) or available.tzinfo is not None or
                available.date() != source_time.date() or available < source_time):
            raise ValueError('报价接收时间不可验证')
        quote = {'code': code, 'time': source_time, 'available_at': available, 'source': source, 'depth_unit': 'shares'}
        for side in ('bid', 'ask'):
            price = Decimal(str(observation[side + '1_price']))
            raw_quantity = Decimal(str(observation[side + '1_qty_raw']))
            # An explicitly empty side can carry a zero price. Preserve the
            # observation so replay can distinguish zero depth from no quote.
            if (not price.is_finite() or price < 0 or not raw_quantity.is_finite() or
                    raw_quantity < 0 or raw_quantity != raw_quantity.to_integral_value() or
                    (price == 0 and raw_quantity > 0)):
                raise ValueError('盘口价格或数量无效')
            quote[side + '_price'] = price
            quote[side + '_shares'] = int(raw_quantity)
    except (KeyError, TypeError, InvalidOperation, OverflowError) as exc:
        raise ValueError('报价字段缺失或无效') from exc
    return {'type': 'quote', 'time': available, 'quote': quote, 'orders': list(orders)}
