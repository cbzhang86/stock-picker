import unittest
from datetime import datetime
from decimal import Decimal

from core.execution_ledger import ExecutionLedger, Order
from core.recommendation_cohort_v5 import reconcile_signals, recommendation_execution_summary


class RecommendationCohortTests(unittest.TestCase):
    def test_signals_without_orders_remain_in_denominator(self):
        at = datetime(2026, 11, 10, 14, 50)
        signals = [{'code': '600000', 'signal_time': at, 'factor': 1},
                   {'code': '000001', 'signal_time': at, 'factor': 2}]
        ledger = ExecutionLedger(10000, is_trading_day=lambda day: True)
        ledger.submit(Order('one', '600000', 'buy', at, Decimal('10'), at, Decimal('10'), 100))
        rows = reconcile_signals(signals, ledger, lambda day: True)
        self.assertEqual([row['status'] for row in rows], ['unfilled', 'not_submitted'])
        self.assertIsNone(rows[1]['net_return'])
        self.assertIsNone(rows[1]['label_available_at'])
        self.assertEqual(rows[1]['factor'], 2)
        self.assertEqual(rows[0]['unfilled_quantity'], 100)
        summary = recommendation_execution_summary(signals, ledger, lambda day: True)
        self.assertEqual(summary['signals'], 2)
        self.assertEqual(summary['submission_rate'], .5)
        self.assertEqual(summary['buy_fill_signal_rate'], 0)
        ledger.fill('one', at, 10, 100, 5)
        summary = recommendation_execution_summary(signals, ledger, lambda day: True)
        self.assertEqual(summary['buy_fill_signal_rate'], .5)
        self.assertEqual(summary['signals_with_open_position'], 1)
        self.assertEqual(summary['signals_fully_closed'], 0)

    def test_unmatched_duplicate_or_overwriting_records_are_rejected(self):
        at = datetime(2026, 11, 10, 14, 50)
        signal = {'code': '600000', 'signal_time': at}
        ledger = ExecutionLedger(10000, is_trading_day=lambda day: True)
        ledger.submit(Order('one', '600000', 'buy', at, Decimal('10'), at, Decimal('10'), 100))
        with self.assertRaises(ValueError):
            reconcile_signals([signal, signal], ledger, lambda day: True)
        with self.assertRaises(ValueError):
            reconcile_signals([], ledger, lambda day: True)
        with self.assertRaises(ValueError):
            reconcile_signals([{**signal, 'net_return': 0.5}], ledger, lambda day: True)
        ledger.submit(Order('two', '600000', 'buy', at, Decimal('10'), at, Decimal('10'), 100))
        with self.assertRaises(ValueError):
            reconcile_signals([signal], ledger, lambda day: True)
