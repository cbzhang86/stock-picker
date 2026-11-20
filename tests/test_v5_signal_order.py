import unittest
from datetime import datetime, timedelta
from decimal import Decimal

from core.execution_ledger import ExecutionLedger
from core.signal_order_v5 import order_from_signal


class SignalOrderTests(unittest.TestCase):
    def setUp(self):
        self.at = datetime(2026, 11, 10, 14, 50)
        self.signal = {'code': '600000', 'signal_time': self.at, 'price': 10,
                       'quote_time': self.at - timedelta(seconds=3),
                       'quote_available_at': self.at - timedelta(seconds=1), 'source': 'fixture'}

    def order(self, signal=None, at=None):
        return order_from_signal(signal or self.signal, order_id='o', submitted_at=at or self.at,
                                 limit_price=10, quantity=100, is_trading_day=lambda day: True)

    def test_signal_creates_unfilled_proposal_with_observed_arrival_price(self):
        order = self.order()
        ledger = ExecutionLedger(10000, is_trading_day=lambda day: True)
        ledger.submit(order)
        self.assertEqual(ledger.orders['o'].remaining, 100)
        self.assertEqual(ledger.orders['o'].arrival_price, Decimal('10'))
        self.assertEqual(ledger.cash, Decimal('10000'))

    def test_late_future_stale_or_auction_inputs_fail(self):
        for signal in ({**self.signal, 'quote_available_at': self.at + timedelta(seconds=1)},
                       {**self.signal, 'quote_time': self.at - timedelta(minutes=3)},
                       {**self.signal, 'source': ''}):
            with self.assertRaises(ValueError):
                self.order(signal)
        with self.assertRaises(ValueError):
            self.order(at=self.at + timedelta(minutes=7))
        with self.assertRaises(ValueError):
            self.order(at=self.at + timedelta(seconds=118))
        morning = self.at.replace(hour=10)
        with self.assertRaises(ValueError):
            self.order({**self.signal, 'signal_time': morning,
                        'quote_time': morning-timedelta(seconds=3),
                        'quote_available_at': morning-timedelta(seconds=1)}, at=morning)
