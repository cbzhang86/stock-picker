import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from core.execution_ledger import ExecutionLedger, Order
from core.continuous_execution import execute_from_quote
from core.execution_costs_v5 import OrderFeeAccumulator


class ContinuousExecutionTests(unittest.TestCase):
    def test_requires_later_quote_and_verified_rules_and_limits_to_depth(self):
        t = datetime(2026, 11, 10, 14, 50)
        ledger = ExecutionLedger(10000, is_trading_day=lambda d: True)
        ledger.submit(Order('o', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 200))
        quote = {'code': '600000', 'time': t + timedelta(seconds=1), 'available_at': t + timedelta(seconds=1), 'ask_price': '9.99', 'ask_shares': 100}
        evidence = self.evidence(ledger.orders['o'], t, 'test-rule')
        self.assertEqual(execute_from_quote(ledger, 'o', quote, 5), 0)
        self.assertEqual(execute_from_quote(ledger, 'o', quote, 5, rule_evidence={**evidence, 'code': '000001'}), 0)
        self.assertEqual(execute_from_quote(ledger, 'o', quote, 5, rule_evidence={**evidence, 'quantity': 100}), 0)
        self.assertEqual(execute_from_quote(ledger, 'o', quote, 5, rule_evidence={**evidence, 'checked_at': t + timedelta(seconds=1)}), 0)
        self.assertEqual(execute_from_quote(ledger, 'o', {**quote, 'available_at': t}, 5, rule_evidence=evidence), 0)
        self.assertEqual(execute_from_quote(ledger, 'o', {**quote, 'available_at': t + timedelta(seconds=7)}, 5, rule_evidence=evidence), 0)
        self.assertEqual(execute_from_quote(ledger, 'o', quote, 5, rule_evidence=evidence), 100)
        self.assertEqual(execute_from_quote(ledger, 'o', quote, 5, rule_evidence=evidence), 0)
        self.assertEqual(ledger.orders['o'].remaining, 100)

    def test_closing_auction_never_uses_continuous_quote_model(self):
        t = datetime(2026, 11, 10, 14, 56, 59)
        ledger = ExecutionLedger(10000, is_trading_day=lambda d: True)
        ledger.submit(Order('o', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 100))
        quote = {'code': '600000', 'time': t + timedelta(seconds=1), 'available_at': t + timedelta(seconds=1), 'ask_price': 10, 'ask_shares': 100}
        evidence = self.evidence(ledger.orders['o'], t, 'test-rule')
        self.assertEqual(execute_from_quote(ledger, 'o', quote, 5, rule_evidence=evidence), 0)

    def test_auction_submission_cannot_be_replayed_using_continuous_only_rules(self):
        submitted = datetime(2026, 11, 10, 9, 24, 59)
        at = submitted.replace(minute=30, second=1)
        ledger = ExecutionLedger(10000, is_trading_day=lambda day: True)
        ledger.submit(Order('o', '600000', 'buy', submitted, Decimal('10'), submitted, Decimal('10'), 100))
        quote = {'code': '600000', 'time': at, 'available_at': at, 'ask_price': 10, 'ask_shares': 100}
        evidence = {**self.evidence(ledger.orders['o'], submitted, 'fixture'), 'eligible': True}
        self.assertEqual(execute_from_quote(ledger, 'o', quote, 5, rule_evidence=evidence), 0)

    def test_t1_sell_can_close_odd_lot_from_a_partial_buy(self):
        from core.order_rules import RuleSnapshot, assess_limit_order

        entry = datetime(2026, 11, 10, 14, 50)
        sell_at = datetime(2026, 11, 11, 9, 35)
        p = Decimal('10')
        ledger = ExecutionLedger(10000, is_trading_day=lambda day: True)
        ledger.submit(Order('buy', '600000', 'buy', entry, p, entry, p, 100))
        ledger.fill('buy', entry, p, 65, 0)
        sell = Order('sell', '600000', 'sell', sell_at, p, sell_at, p, 65)
        ledger.submit(sell)
        rules = RuleSnapshot(sell.code, sell_at, 'fixture', False, Decimal('9'), Decimal('11'), Decimal('.01'),
                             100, 100, sellable_quantity=65)
        at = sell_at + timedelta(seconds=1)
        quote = {'code': sell.code, 'time': at, 'available_at': at, 'bid_price': p, 'bid_shares': 65}
        self.assertEqual(execute_from_quote(ledger, 'sell', quote, 0, rule_evidence=assess_limit_order(sell, rules)), 65)
        self.assertEqual(ledger.closed_lots[0]['quantity'], 65)

    def test_noncontinuous_source_quote_cannot_fill_after_lunch_opens(self):
        submitted = datetime(2026, 11, 10, 11, 29, 59)
        ledger = ExecutionLedger(10000, is_trading_day=lambda day: True)
        ledger.submit(Order('o', '600000', 'buy', submitted, Decimal('10'), submitted, Decimal('10'), 100))
        evidence = self.evidence(ledger.orders['o'], submitted, 'test-rule')
        afternoon = datetime(2026, 11, 10, 13)
        quote = {'code': '600000', 'time': afternoon - timedelta(seconds=1), 'available_at': afternoon,
                 'ask_price': 10, 'ask_shares': 100}
        self.assertEqual(execute_from_quote(ledger, 'o', quote, 5, rule_evidence=evidence), 0)
        self.assertEqual(ledger.orders['o'].remaining, 100)
        quote.update(time=afternoon + timedelta(seconds=1), available_at=afternoon + timedelta(seconds=1))
        self.assertEqual(execute_from_quote(ledger, 'o', quote, 5, rule_evidence=evidence), 100)

    def test_rejected_fill_does_not_consume_fee_accumulator(self):
        t = datetime(2026, 11, 10, 14, 50)
        ledger = ExecutionLedger(1000, is_trading_day=lambda d: True)
        ledger.submit(Order('o', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 100))
        quote = {'code': '600000', 'time': t + timedelta(seconds=1), 'available_at': t + timedelta(seconds=1),
                 'ask_price': 10, 'ask_shares': 100}
        fees = OrderFeeAccumulator('buy', '0.0003', '5', '0.00001', '0.0005')
        with self.assertRaises(ValueError):
            execute_from_quote(ledger, 'o', quote, fees,
                               rule_evidence=self.evidence(ledger.orders['o'], t, 'test'))
        self.assertEqual(fees.notional, 0)

    def test_cost_components_can_be_reconstructed_after_fill(self):
        t = datetime(2026, 11, 10, 14, 50)
        ledger = ExecutionLedger(10000, is_trading_day=lambda d: True)
        ledger.submit(Order('o', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 100))
        quote = {'code': '600000', 'time': t + timedelta(seconds=1), 'available_at': t + timedelta(seconds=1),
                 'ask_price': 10, 'ask_shares': 100}
        fees = OrderFeeAccumulator('buy', '0.0003', '5', '0.00001', '0.0005')
        execute_from_quote(ledger, 'o', quote, fees,
                           rule_evidence=self.evidence(ledger.orders['o'], t, 'test'))
        restored = OrderFeeAccumulator('buy', '0.0003', '5', '0.00001', '0.0005')
        restored.replay_fills(ledger.orders['o'].fills)
        self.assertEqual(restored.notional, Decimal('1000'))
        self.assertEqual(restored.commission_charged, Decimal('5'))

    @staticmethod
    def evidence(order, at, source):
        from core.order_rules import RuleSnapshot, assess_limit_order
        return assess_limit_order(order, RuleSnapshot(order.code, at, source, False,
                                  Decimal('9'), Decimal('11'), Decimal('.01'), 100, 100))
