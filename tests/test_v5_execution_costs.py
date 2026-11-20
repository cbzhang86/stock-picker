import unittest
from decimal import Decimal
from core.execution_costs_v5 import OrderFeeAccumulator


class FeeAccountingTests(unittest.TestCase):
    def test_minimum_commission_applied_once_across_partial_fills(self):
        fees = OrderFeeAccumulator('buy', '0.0003', '5', '0.00001', '0.0005')
        first = fees.charge(100, 10)
        second = fees.charge(100, 10)
        self.assertEqual(first['commission'], Decimal('5'))
        self.assertEqual(second['commission'], Decimal('0'))
        self.assertEqual(first['stamp'] + second['stamp'], Decimal('0'))
        self.assertEqual(first['transfer'] + second['transfer'], Decimal('0.02'))

    def test_stamp_only_on_sell(self):
        fees = OrderFeeAccumulator('sell', '0.0003', '5', '0.00001', '0.0005')
        self.assertEqual(fees.charge(100, 10)['stamp'], Decimal('0.50'))

    def test_preview_does_not_mutate_fee_state(self):
        fees = OrderFeeAccumulator('buy', '0.0003', '5', '0.00001', '0.0005')
        self.assertEqual(fees.preview(100, 10), fees.preview(100, 10))
        self.assertEqual(fees.notional, Decimal('0'))
