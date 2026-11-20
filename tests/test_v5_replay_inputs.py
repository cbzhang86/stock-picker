import unittest
from datetime import datetime, timedelta
from decimal import Decimal

from core.execution_ledger import Order
from core.quote_replay import replay
from core.replay_inputs_v5 import quote_event_from_observation
from core.order_rules import RuleSnapshot, assess_limit_order


class ReplayInputTests(unittest.TestCase):
    def setUp(self):
        self.at = datetime(2026, 11, 10, 14, 50)
        self.observation = {'code': '600000', 'source_time': '20261110145001',
                            'received_at': '2026-11-10T14:50:02', 'source': 'test',
                            'depth_unit': 'shares', 'bid1_price': '9.99', 'ask1_price': '10',
                            'bid1_qty_raw': 150, 'ask1_qty_raw': 100}

    def test_unknown_depth_and_bad_timestamp_are_rejected(self):
        for change in ({'depth_unit': 'source_native_unknown'},
                       {'received_at': '2026-11-10T14:50:00'},
                       {'ask1_qty_raw': 1.5}, {'ask1_price': 0}, {'source': ''}):
            with self.assertRaises(ValueError):
                quote_event_from_observation({**self.observation, **change}, [])

    def test_recorded_quote_can_drive_partial_fill_after_decision(self):
        order = Order('o', '600000', 'buy', self.at, Decimal('10'), self.at, Decimal('10'), 200)
        evidence = assess_limit_order(order, RuleSnapshot('600000', self.at, 'fixture', False,
                                      Decimal('9'), Decimal('11'), Decimal('.01'), 100, 100))
        event = quote_event_from_observation(
            {**self.observation, 'bid1_price': 0, 'bid1_qty_raw': 0},
            [{'order_id': 'o', 'rule_evidence': evidence}])
        ledger, _ = replay([{'type': 'order', 'time': self.at, 'order': order}, event], 10000,
                           lambda d: True, lambda oid, qty, price: 0,
                           risk_for_order=lambda ledger, order, event: [])
        self.assertEqual(ledger.orders['o'].remaining, 100)
        self.assertEqual(ledger.orders['o'].fills[0]['time'], self.at + timedelta(seconds=2))


if __name__ == '__main__':
    unittest.main()
