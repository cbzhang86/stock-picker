import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from core.execution_ledger import Order
from core.order_rules import RuleSnapshot, assess_limit_order


class OrderRulesTests(unittest.TestCase):
    def test_odd_lot_sell_requires_verified_available_balance(self):
        at = datetime(2026, 11, 10, 10)
        p = Decimal('10')
        for code, minimum, step, balance, quantity, side, allowed in (
                ('600000', 100, 100, 299, 199, 'sell', True),
                ('000001', 100, 100, 299, 99, 'sell', True),
                ('000001', 100, 100, 299, 198, 'sell', False),
                ('000001', 100, 100, None, 99, 'sell', False),
                ('000001', 100, 100, 99, 99, 'buy', False),
                ('688548', 200, 1, 199, 199, 'sell', True),
                ('688548', 200, 1, 199, 198, 'sell', False),
                ('688548', 200, 1, 199, 200, 'sell', False)):
            with self.subTest(code=code, quantity=quantity, side=side, balance=balance):
                order = Order('o', code, side, at, p, at, p, quantity)
                rules = RuleSnapshot(code, at, 'fixture', False, Decimal('9'), Decimal('11'), Decimal('.01'),
                                     minimum, step, sellable_quantity=balance)
                self.assertIs(assess_limit_order(order, rules)['eligible'], allowed)

    def test_continuous_limits_cannot_approve_closing_auction_order(self):
        start = datetime(2026, 11, 10, 14, 56, 59)
        for at, eligible in ((start, True), (start + timedelta(seconds=1), False)):
            order = Order('o', '600000', 'sell', at, Decimal('10'), at, Decimal('10'), 100)
            rules = RuleSnapshot('600000', at, 'fixture', False, Decimal('9'), Decimal('11'), Decimal('.01'), 100, 100)
            self.assertIs(assess_limit_order(order, rules)['eligible'], eligible)

    def test_price_band_lot_and_time_are_checked_without_guessing(self):
        t = datetime(2026, 11, 10, 14, 50)
        order = Order('o', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 100)
        rules = RuleSnapshot('600000', t, 'dated-exchange-data', False,
                             Decimal('9'), Decimal('11'), Decimal('0.01'), 100, 100)
        self.assertTrue(assess_limit_order(order, rules)['eligible'])
        self.assertFalse(assess_limit_order(order, RuleSnapshot(**{**rules.__dict__, 'observed_at': t + timedelta(seconds=1)}))['eligible'])
        self.assertFalse(assess_limit_order(order, RuleSnapshot(**{**rules.__dict__, 'observed_at': t - timedelta(seconds=6)}))['eligible'])
        self.assertFalse(assess_limit_order(order, RuleSnapshot(**{**rules.__dict__, 'upper_price': Decimal('9.99')}))['eligible'])
        self.assertFalse(assess_limit_order(order, RuleSnapshot(**{**rules.__dict__, 'suspended': True}))['eligible'])
