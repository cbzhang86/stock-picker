import unittest
import tempfile
from pathlib import Path
from datetime import datetime, timedelta
from decimal import Decimal
from core.execution_ledger import Order
from core.quote_replay import replay
from core.ledger_store import save_ledger, load_ledger
from core.ledger_metrics import performance_from_ledger
from core.execution_costs_v5 import OrderFeeAccumulator
from core.order_rules import RuleSnapshot, assess_limit_order


def evidence(order, at, source='test'):
    return assess_limit_order(order, RuleSnapshot(order.code, at, source, False,
                              Decimal('9'), Decimal('11'), Decimal('.01'), 100, 100))


class QuoteReplayTests(unittest.TestCase):
    def test_no_fill_before_decision_and_partial_fill_is_marked(self):
        t = datetime(2026, 11, 10, 14, 50)
        order = Order('o', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 200,
                      arrival_price=Decimal('9.99'), arrival_time=t)
        quote = {'time': t + timedelta(seconds=1), 'available_at': t + timedelta(seconds=1), 'code': '600000', 'ask_price': '10', 'ask_shares': 100}
        events = [{'type': 'order', 'time': t, 'order': order},
                  {'type': 'quote', 'time': quote['time'], 'quote': quote,
                   'orders': [{'order_id': 'o', 'rule_evidence': evidence(order, t, 'test-rule')}]},
                  {'type': 'mark', 'time': t + timedelta(minutes=10), 'prices': {'600000': {'price': '10', 'market_time': t + timedelta(minutes=10), 'available_at': t + timedelta(minutes=10), 'source': 'test'}}}]
        ledger, marks = replay(events, 10000, lambda d: True, lambda oid, qty, price: Decimal('5'), risk_for_order=lambda ledger, order, event: [])
        self.assertEqual(marks, [Decimal('10000'), Decimal('9995')])
        self.assertEqual(ledger.orders['o'].remaining, 100)
        metrics = performance_from_ledger(ledger)
        self.assertEqual(metrics['fill_rate'], 0.5)
        self.assertEqual(metrics['fees'], 5.0)
        self.assertEqual(metrics['slippage_cost'], 1.0)
        self.assertAlmostEqual(metrics['total_return'], -0.0005)
        self.assertEqual(ledger._last_event, t + timedelta(minutes=10))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'ledger.db'
            save_ledger(path, 'run', ledger)
            restored = load_ledger(path, 'run', lambda d: True)
            self.assertEqual(restored.marks[0]['prices']['600000'], Decimal('10'))
            self.assertEqual(restored.orders['o'].fills[0]['rule_source'], 'test-rule')
            self.assertEqual(restored._last_event, t + timedelta(minutes=10))
            self.assertEqual(performance_from_ledger(restored), metrics)

    def test_out_of_order_events_are_rejected(self):
        t = datetime(2026, 11, 10, 14, 50)
        events = [{'type': 'mark', 'time': t, 'prices': {}},
                  {'type': 'mark', 'time': t - timedelta(seconds=1), 'prices': {}}]
        with self.assertRaises(ValueError):
            replay(events, 100, lambda d: True, lambda oid, qty, price: 0)

    def test_missing_daily_mark_is_not_silently_omitted(self):
        t = datetime(2026, 11, 9, 15, 0)
        events = [{'type': 'mark', 'time': t, 'prices': {}},
                  {'type': 'mark', 'time': t + timedelta(days=2), 'prices': {}}]
        with self.assertRaises(ValueError):
            replay(events, 100, lambda d: True, lambda oid, qty, price: 0)

    def test_mark_cannot_use_future_price(self):
        t = datetime(2026, 11, 10, 14, 50)
        order = Order('o', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 100)
        qt = t + timedelta(seconds=1)
        close = t + timedelta(minutes=10)
        events = [{'type': 'order', 'time': t, 'order': order},
                  {'type': 'quote', 'time': qt, 'quote': {'time': qt, 'available_at': qt, 'code': '600000',
                   'ask_price': 10, 'ask_shares': 100}, 'orders': [{'order_id': 'o', 'rule_evidence':
                   evidence(order, t)}]},
                  {'type': 'mark', 'time': close, 'prices': {'600000': {'price': 10, 'market_time': close,
                   'available_at': close + timedelta(minutes=1), 'source': 'test'}}}]
        with self.assertRaises(ValueError):
            replay(events, 10000, lambda d: True, lambda oid, qty, price: 5,
                   risk_for_order=lambda ledger, order, event: [])

    def test_partial_fills_share_one_order_fee_schedule(self):
        t = datetime(2026, 11, 10, 14, 50)
        order = Order('o', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 200)
        rule = evidence(order, t)
        events = [{'type': 'order', 'time': t, 'order': order}]
        for seconds in (1, 2):
            qt = t + timedelta(seconds=seconds)
            events.append({'type': 'quote', 'time': qt,
                           'quote': {'code': '600000', 'time': qt, 'available_at': qt,
                                     'ask_price': 10, 'ask_shares': 100},
                           'orders': [{'order_id': 'o', 'rule_evidence': rule}]})
        events.append({'type': 'mark', 'time': t + timedelta(minutes=10), 'prices': {'600000': {'price': 10, 'market_time': t + timedelta(minutes=10), 'available_at': t + timedelta(minutes=10), 'source': 'test'}}})
        fee = OrderFeeAccumulator('buy', '0.0003', '5', '0.00001', '0.0005')
        ledger, _ = replay(events, 10000, lambda d: True, {'o': fee}, risk_for_order=lambda ledger, order, event: [])
        self.assertEqual(sum(fill['fee'] for fill in ledger.orders['o'].fills), Decimal('5.02'))

    def test_fee_accumulators_are_fresh_unique_and_match_order_side(self):
        t = datetime(2026, 11, 10, 14, 50)
        order = Order('o', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 100)
        events = [{'type': 'order', 'time': t, 'order': order}]
        fresh = OrderFeeAccumulator('buy', '0.0003', '5', '0.00001', '0.0005')
        with self.assertRaisesRegex(ValueError, '共用'):
            replay(events, 10000, lambda d: True, {'o': fresh, 'other': fresh},
                   risk_for_order=lambda ledger, order, event: [])
        fresh.charge(100, 10)
        with self.assertRaisesRegex(ValueError, '全新'):
            replay(events, 10000, lambda d: True, {'o': fresh},
                   risk_for_order=lambda ledger, order, event: [])
        sell_fee = OrderFeeAccumulator('sell', '0.0003', '5', '0.00001', '0.0005')
        with self.assertRaisesRegex(ValueError, '方向'):
            replay(events, 10000, lambda d: True, {'o': sell_fee},
                   risk_for_order=lambda ledger, order, event: [])

    def test_risk_rejection_is_recorded_and_never_filled(self):
        t = datetime(2026, 11, 10, 14, 50)
        order = Order('o', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 100)
        qt = t + timedelta(seconds=1)
        events = [{'type': 'order', 'time': t, 'order': order},
                  {'type': 'quote', 'time': qt,
                   'quote': {'code': '600000', 'time': qt, 'available_at': qt, 'ask_price': 10, 'ask_shares': 100},
                   'orders': [{'order_id': 'o', 'rule_evidence': evidence(order, t)}]},
                  {'type': 'mark', 'time': t + timedelta(minutes=10), 'prices': {}}]
        ledger, _ = replay(events, 10000, lambda d: True, lambda oid, qty, price: 5,
                           risk_for_order=lambda ledger, order, event: ['风险上限'])
        self.assertEqual(ledger.orders['o'].rejected_reason, '风险上限')
        self.assertEqual(ledger.orders['o'].fills, [])
        self.assertEqual(performance_from_ledger(ledger)['rejected_orders'], 1)

    def test_portfolio_risk_controls_are_applied_before_order(self):
        from core.risk_controls_v5 import RiskLimits, check_buy
        t = datetime(2026, 11, 10, 14, 50)
        order = Order('o', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 200)
        limits = RiskLimits(3, Decimal('.1'), Decimal('.8'), Decimal('.05'), Decimal('.1'), 3, Decimal('5000'))
        events = [{'type': 'order', 'time': t, 'order': order},
                  {'type': 'mark', 'time': t + timedelta(minutes=10), 'prices': {}}]
        def risk(ledger, candidate, event):
            return check_buy(ledger, candidate, {}, limits=limits, previous_equity=10000,
                             peak_equity=10000, losing_days=0, estimated_fee=5,
                             pending_fee_reserve=0, valuation_time=t)
        ledger, _ = replay(events, 10000, lambda d: True, lambda oid, qty, price: 5, risk_for_order=risk)
        self.assertIn('单票仓位超限', ledger.orders['o'].rejected_reason)
