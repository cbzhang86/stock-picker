import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from core.execution_ledger import ExecutionLedger, Order
from core.ledger_metrics import equity_metrics
from core.ledger_metrics import performance_from_ledger


class EquityMetricTests(unittest.TestCase):
    def test_drawdown_and_tail_use_daily_equity(self):
        result = equity_metrics([100, 110, 99, 108.9], tail_probability=0.34)
        self.assertAlmostEqual(result['total_return'], 0.089)
        self.assertAlmostEqual(result['max_drawdown'], 0.1)
        self.assertAlmostEqual(result['cvar_return'], 0.0)
        self.assertEqual(result['trading_days'], 3)

    def test_invalid_and_constant_series(self):
        with self.assertRaises(ValueError):
            equity_metrics([100, 0])
        result = equity_metrics([100, 100, 100])
        self.assertIsNone(result['sharpe'])
        self.assertIsNone(result['calmar'])

    def test_metrics_reject_omitted_opening_day_and_post_mark_orders(self):
        start = datetime(2026, 11, 9, 14, 50)
        ledger = ExecutionLedger(10000, is_trading_day=lambda day: day.weekday() < 5)
        ledger.submit(Order('one', '600000', 'buy', start, Decimal('10'), start, Decimal('10'), 100))
        ledger.marks = [{'time': start + timedelta(days=1, minutes=10), 'equity': Decimal('10000')}]
        with self.assertRaisesRegex(ValueError, '首个估值'):
            performance_from_ledger(ledger)
        ledger.marks = [{'time': start + timedelta(minutes=10), 'equity': Decimal('10000')}]
        later = start + timedelta(days=1)
        ledger.submit(Order('two', '600000', 'buy', later, Decimal('10'), later, Decimal('10'), 100))
        with self.assertRaisesRegex(ValueError, '末次估值'):
            performance_from_ledger(ledger)

    def test_metrics_validate_calendar_and_allow_weekends(self):
        ledger = ExecutionLedger(10000, is_trading_day=lambda day: day.weekday() < 5)
        friday = datetime(2026, 11, 6, 15)
        ledger.marks = [{'time': friday, 'equity': Decimal('10000')},
                        {'time': friday + timedelta(days=3), 'equity': Decimal('10000')}]
        self.assertEqual(performance_from_ledger(ledger)['trading_days'], 2)
        ledger.marks.append({'time': friday + timedelta(days=5), 'equity': Decimal('10000')})
        with self.assertRaisesRegex(ValueError, '逐日净值'):
            performance_from_ledger(ledger)

    def test_intermediate_day_event_after_mark_is_not_in_daily_equity(self):
        start = datetime(2026, 11, 9, 15)
        ledger = ExecutionLedger(10000, is_trading_day=lambda day: day.weekday() < 5)
        later = start + timedelta(minutes=1)
        ledger.submit(Order('late', '600000', 'buy', later, Decimal('10'), later, Decimal('10'), 100))
        ledger.marks = [{'time': start, 'equity': Decimal('10000')},
                        {'time': start + timedelta(days=1), 'equity': Decimal('10000')}]
        with self.assertRaisesRegex(ValueError, '晚于当日估值'):
            performance_from_ledger(ledger)

    def test_side_fill_rates_and_closed_lot_net_return(self):
        at = datetime(2026, 11, 10, 14, 50)
        ledger = ExecutionLedger(10000, is_trading_day=lambda day: True)
        ledger.submit(Order('buy', '600000', 'buy', at, Decimal('10'), at, Decimal('10'), 200))
        ledger.fill('buy', at, 10, 100, 5)
        ledger.submit(Order('rejected', '000001', 'buy', at, Decimal('10'), at, Decimal('10'), 100))
        ledger.orders['rejected'].rejected_reason = 'risk'
        exit_at = at + timedelta(days=1)
        ledger.submit(Order('sell', '600000', 'sell', exit_at, Decimal('11'), exit_at, Decimal('11'), 100))
        ledger.fill('sell', exit_at, 11, 100, 5)
        ledger.marks = [{'time': at + timedelta(minutes=10), 'equity': Decimal('9995')},
                        {'time': exit_at + timedelta(minutes=10), 'equity': Decimal('10090')}]
        result = performance_from_ledger(ledger)
        self.assertAlmostEqual(result['execution_by_side']['buy']['quantity_fill_rate'], 1 / 3)
        self.assertEqual(result['execution_by_side']['buy']['partial_fill_orders'], 1)
        self.assertEqual(result['execution_by_side']['buy']['rejected_orders'], 1)
        self.assertEqual(result['execution_by_side']['sell']['quantity_fill_rate'], 1)
        self.assertAlmostEqual(result['mean_closed_lot_net_return'], 90 / 1005)
