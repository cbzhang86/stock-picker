import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from core.execution_ledger import ExecutionLedger, Order
from core.risk_controls_v5 import RiskLimits, check_buy


class RiskControlTests(unittest.TestCase):
    def test_pending_orders_reserve_cash_and_position(self):
        t = datetime(2026, 11, 10, 14, 50)
        ledger = ExecutionLedger(10000)
        ledger.submit(Order('a', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 400))
        order = Order('b', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 200)
        limits = RiskLimits(3, Decimal('.5'), Decimal('.8'), Decimal('.05'), Decimal('.1'), 3, Decimal('5000'))
        reasons = check_buy(ledger, order, {}, limits=limits, previous_equity=10000,
                            peak_equity=10000, losing_days=0, estimated_fee=5, pending_fee_reserve=5, valuation_time=t)
        self.assertIn('单票仓位超限', reasons)

    def test_drawdown_and_losing_streak_block(self):
        t = datetime(2026, 11, 10, 14, 50)
        ledger = ExecutionLedger(8000)
        order = Order('b', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 100)
        limits = RiskLimits(3, Decimal('.5'), Decimal('.8'), Decimal('.05'), Decimal('.1'), 3, Decimal('5000'))
        reasons = check_buy(ledger, order, {}, limits=limits, previous_equity=10000,
                            peak_equity=10000, losing_days=3, estimated_fee=5, pending_fee_reserve=0, valuation_time=t)
        self.assertIn('日亏损达到限制', reasons)
        self.assertIn('回撤达到限制', reasons)
        self.assertIn('连续亏损天数达到限制', reasons)

    def test_previous_day_unfilled_order_does_not_reserve_today_cash(self):
        t = datetime(2026, 11, 10, 14, 50)
        ledger = ExecutionLedger(10000)
        ledger.submit(Order('old', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 400))
        tomorrow = t + timedelta(days=1)
        order = Order('new', '600000', 'buy', tomorrow, Decimal('10'), tomorrow, Decimal('10'), 200)
        limits = RiskLimits(3, Decimal('.5'), Decimal('.8'), Decimal('.05'), Decimal('.1'), 3, Decimal('5000'))
        reasons = check_buy(ledger, order, {}, limits=limits, previous_equity=10000,
                            peak_equity=10000, losing_days=0, estimated_fee=5,
                            pending_fee_reserve=0, valuation_time=tomorrow)
        self.assertEqual(reasons, [])
