"""Research execution ledger. Does not submit orders or infer fills from OHLC.

Prices, fees and fills must be supplied by an execution model or observed record.
This ledger is intentionally separate from legacy backtest results.
"""
from dataclasses import dataclass, field
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from decimal import Decimal


def _money(value):
    value = Decimal(str(value))
    if not value.is_finite() or value < 0:
        raise ValueError('金额必须为有限非负数')
    return value


@dataclass
class Order:
    order_id: str
    code: str
    side: str
    signal_time: datetime
    signal_price: Decimal
    submitted_at: datetime
    limit_price: Decimal
    quantity: int
    exit_reason: str = ''
    fills: list = field(default_factory=list)
    canceled_at: datetime = None
    rejected_reason: str = ''
    arrival_price: Decimal = None
    arrival_time: datetime = None

    @property
    def remaining(self):
        return self.quantity - sum(f['quantity'] for f in self.fills)


class ExecutionLedger:
    """In-memory ledger for a single account; monetary amounts use Decimal."""
    def __init__(self, initial_cash, is_trading_day=None, can_cancel=None):
        self.cash = _money(initial_cash)
        self.initial_cash = self.cash
        self.orders = {}
        self.lots = {}
        self._last_event = None
        self._is_trading_day = is_trading_day
        self._can_cancel = can_cancel
        self._consumed_quotes = {}
        self._next_fill_sequence = 0
        self.closed_lots = []
        self.marks = []
        self.cash_distributions = []

    def credit_cash_distribution(self, code, at, *, record_date, ex_date, net_per_share, available_at, source):
        """Credit confirmed net cash paid by the opening of the next session.

        Lots still open from the record date receive the credit. This covers
        distributions where the net cash is known and usable before trading.
        """
        self._check_time(at)
        rate = _money(net_per_share)
        if (not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit() or
                not isinstance(source, str) or not source.strip() or
                type(record_date) is not date or record_date >= at.date() or
                type(ex_date) is not date or ex_date != at.date() or
                not isinstance(available_at, datetime) or available_at.tzinfo is not None or
                available_at > at or at.time() > time(9, 30) or rate <= 0):
            raise ValueError('只支持已确认且于除息日开盘前到账的净现金分派')
        calendar = self._is_trading_day
        if not callable(calendar) or calendar(record_date) is not True or calendar(at.date()) is not True:
            raise ValueError('现金分派的登记日或到账日交易日历未核验')
        day = record_date + timedelta(days=1)
        while day < at.date():
            if calendar(day) is not False:
                raise ValueError('现金分派须在登记日之后的首个交易日到账')
            day += timedelta(days=1)
        if any(row['code'] == code and row['time'].date() == at.date() for row in self.cash_distributions):
            raise ValueError('同证券同日现金分派已记录')
        if any(order.code == code and order.submitted_at.date() == at.date() for order in self.orders.values()):
            raise ValueError('现金分派必须在当日该证券委托之前入账')

        eligible = [lot for lot in self.lots.get(code, ()) if lot['quantity'] > 0 and lot['date'] <= record_date]
        quantity = sum(lot['quantity'] for lot in eligible)
        total = rate * quantity
        for lot in eligible:
            lot['net_proceeds'] += rate * lot['quantity']
        self.cash += total
        self.cash_distributions.append({'code': code, 'time': at, 'record_date': record_date,
                                        'available_at': available_at, 'net_per_share': rate,
                                        'source': source, 'quantity': quantity, 'total': total})
        self._last_event = at

    def _check_time(self, at):
        if not isinstance(at, datetime) or at.tzinfo is not None or (self._last_event is not None and at < self._last_event):
            raise ValueError('账本事件必须按时间顺序记录')

    def submit(self, order):
        self._check_time(order.submitted_at)
        if order.order_id in self.orders or order.side not in ('buy', 'sell'):
            raise ValueError('重复订单或无效方向')
        if order.fills or order.canceled_at is not None or order.rejected_reason:
            raise ValueError('新订单不能包含成交或撤单状态')
        if not order.code or isinstance(order.quantity, bool) or not isinstance(order.quantity, int) or order.quantity <= 0:
            raise ValueError('证券代码或委托数量无效')
        if (not isinstance(order.signal_time, datetime) or order.signal_time.tzinfo is not None or
                order.submitted_at < order.signal_time or _money(order.limit_price) <= 0 or _money(order.signal_price) <= 0):
            raise ValueError('委托时间或价格无效')
        if (order.arrival_price is None) != (order.arrival_time is None):
            raise ValueError('到达基准价格和时间必须同时提供')
        if order.arrival_time is not None and (not isinstance(order.arrival_time, datetime) or
                order.arrival_time.tzinfo is not None or order.arrival_time > order.submitted_at or
                order.arrival_time.date() != order.submitted_at.date() or _money(order.arrival_price) <= 0):
            raise ValueError('到达基准不可用于该委托')
        self.orders[order.order_id] = deepcopy(order)
        self._last_event = order.submitted_at

    def cancel(self, order_id, at):
        self._check_time(at)
        order = self.orders[order_id]
        if (self._is_trading_day is None or self._is_trading_day(at.date()) is not True or
                self._can_cancel is None or self._can_cancel(order.code, at) is not True):
            raise ValueError('撤单时间或适用交易规则不可验证')
        if (order.rejected_reason or order.canceled_at is not None or order.remaining == 0 or
                at < order.submitted_at or at.date() != order.submitted_at.date()):
            raise ValueError('订单不可撤销')
        if order.fills and at < order.fills[-1]['time']:
            raise ValueError('撤单时间早于成交')
        order.canceled_at = at
        self._last_event = at

    def fill(self, order_id, at, price, quantity, fee):
        self._check_time(at)
        if self._is_trading_day is None or self._is_trading_day(at.date()) is not True:
            raise ValueError('成交日历未知或非交易日')
        order = self.orders[order_id]
        price, fee = _money(price), _money(fee)
        if (order.rejected_reason or order.canceled_at is not None or at < order.submitted_at or
                at.date() != order.submitted_at.date() or (order.fills and at < order.fills[-1]['time'])):
            raise ValueError('成交时间或订单状态无效')
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0 or quantity > order.remaining or price <= 0:
            raise ValueError('成交数量或价格无效')
        if (order.side == 'buy' and price > _money(order.limit_price)) or (order.side == 'sell' and price < _money(order.limit_price)):
            raise ValueError('成交价格违反限价')
        value = price * quantity
        event_sequence = self._next_fill_sequence
        realized_pnl = None
        lots = self.lots.setdefault(order.code, [])
        if order.side == 'buy':
            if value + fee > self.cash:
                raise ValueError('现金不足')
            self.cash -= value + fee
            lots.append({'date': at.date(), 'entry_time': at, 'quantity': quantity,
                         'entry_fill_event_sequence': event_sequence,
                         'initial_quantity': quantity, 'cost': value + fee,
                         'initial_cost': value + fee, 'net_proceeds': Decimal('0')})
        else:
            if fee > value:
                raise ValueError('卖出费用超过成交金额')
            if sum(lot['quantity'] for lot in lots if lot['date'] < at.date()) < quantity:
                raise ValueError('可卖数量不足：买入当日不可卖')
            left = quantity
            cost_basis = Decimal('0')
            for lot in lots:
                if lot['date'] >= at.date() or lot['quantity'] == 0 or left == 0:
                    continue
                used = min(left, lot['quantity'])
                used_cost = lot['cost'] * Decimal(used) / Decimal(lot['quantity'])
                cost_basis += used_cost
                lot['cost'] -= used_cost
                lot['quantity'] -= used
                lot['net_proceeds'] += (value - fee) * Decimal(used) / Decimal(quantity)
                if lot['quantity'] == 0:
                    self.closed_lots.append({'code': order.code, 'entry_time': lot['entry_time'],
                                             'entry_fill_event_sequence': lot.get('entry_fill_event_sequence'),
                                             'exit_time': at, 'quantity': lot['initial_quantity'],
                                             'cost': lot['initial_cost'],
                                             'net_proceeds': lot['net_proceeds'],
                                             'net_pnl': lot['net_proceeds'] - lot['initial_cost']})
                left -= used
            self.cash += value - fee
            realized_pnl = value - fee - cost_basis
        slippage = None
        if order.arrival_price is not None:
            difference = price - _money(order.arrival_price)
            slippage = difference * quantity * (1 if order.side == 'buy' else -1)
        order.fills.append({'time': at, 'price': price, 'quantity': quantity, 'fee': fee,
                            'event_sequence': event_sequence,
                            'realized_pnl': realized_pnl, 'slippage_cost': slippage})
        self._next_fill_sequence += 1
        self._last_event = at

    def equity(self, prices):
        """Mark open lots at supplied prices; missing marks are an error."""
        value = self.cash
        for code, lots in self.lots.items():
            quantity = sum(lot['quantity'] for lot in lots)
            if quantity:
                if code not in prices or _money(prices[code]) <= 0:
                    raise ValueError('持仓缺少有效估值')
                value += _money(prices[code]) * quantity
        return value
