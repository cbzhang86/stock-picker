"""Explicit per-order transaction fee accounting; rates are caller supplied."""
from decimal import Decimal, ROUND_HALF_UP


def _decimal(value):
    out = Decimal(str(value))
    if not out.is_finite() or out < 0:
        raise ValueError('费率或金额无效')
    return out


def _fen(value):
    return value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


class OrderFeeAccumulator:
    """Allocate minimum commission once across partial fills of one order.

    The caller selects rates applicable to the exchange, security, broker and
    transaction date. No rate or historical rule is guessed by this module.
    """
    def __init__(self, side, commission_rate, minimum_commission, transfer_rate, stamp_rate):
        if side not in ('buy', 'sell'):
            raise ValueError('交易方向无效')
        self.side = side
        self.commission_rate = _decimal(commission_rate)
        self.minimum = _decimal(minimum_commission)
        self.transfer_rate = _decimal(transfer_rate)
        self.stamp_rate = _decimal(stamp_rate)
        self.notional = Decimal('0')
        self.commission_charged = Decimal('0')
        self.transfer_charged = Decimal('0')
        self.stamp_charged = Decimal('0')

    def preview(self, quantity, price):
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise ValueError('成交数量无效')
        price = _decimal(price)
        if price <= 0:
            raise ValueError('成交价格无效')
        notional = self.notional + price * quantity
        commission_total = max(self.minimum, _fen(notional * self.commission_rate))
        transfer_total = _fen(notional * self.transfer_rate)
        stamp_total = _fen(notional * self.stamp_rate) if self.side == 'sell' else Decimal('0')
        components = {'commission': commission_total - self.commission_charged,
                      'transfer': transfer_total - self.transfer_charged,
                      'stamp': stamp_total - self.stamp_charged}
        components['total'] = sum(components.values(), Decimal('0'))
        return components

    def charge(self, quantity, price):
        components = self.preview(quantity, price)
        self.notional += _decimal(price) * quantity
        self.commission_charged += components['commission']
        self.transfer_charged += components['transfer']
        self.stamp_charged += components['stamp']
        return components

    def replay_fills(self, fills):
        """Rebuild state using the same fee schedule, rejecting mismatched history."""
        if self.notional:
            raise ValueError('只能向全新费用状态回放成交')
        trial = OrderFeeAccumulator(self.side, self.commission_rate, self.minimum,
                                    self.transfer_rate, self.stamp_rate)
        for fill in fills:
            expected = trial.preview(fill['quantity'], fill['price'])
            stored = fill.get('fee_components')
            if stored is None or expected != stored or expected['total'] != fill['fee']:
                raise ValueError('历史费用与当前费率不一致')
            trial.charge(fill['quantity'], fill['price'])
        self.notional = trial.notional
        self.commission_charged = trial.commission_charged
        self.transfer_charged = trial.transfer_charged
        self.stamp_charged = trial.stamp_charged


def fee_schedule(accumulator):
    """Return the immutable rates needed to reproduce an order's fees."""
    if not isinstance(accumulator, OrderFeeAccumulator):
        raise ValueError('费用状态类型无效')
    return {
        'version': 1,
        'commission_rate': str(accumulator.commission_rate),
        'minimum_commission': str(accumulator.minimum),
        'transfer_rate': str(accumulator.transfer_rate),
        'stamp_rate': str(accumulator.stamp_rate),
    }


def accumulator_from_schedule(side, schedule):
    """Build a fresh accumulator from a stored, strictly versioned schedule."""
    required = {'version', 'commission_rate', 'minimum_commission',
                'transfer_rate', 'stamp_rate'}
    if not isinstance(schedule, dict) or set(schedule) != required or schedule.get('version') != 1:
        raise ValueError('费用费率表无效')
    return OrderFeeAccumulator(side, schedule['commission_rate'],
                               schedule['minimum_commission'],
                               schedule['transfer_rate'], schedule['stamp_rate'])
