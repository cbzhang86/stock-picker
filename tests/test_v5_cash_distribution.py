import json
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from core.execution_ledger import ExecutionLedger, Order
from core.ledger_labels_v5 import closed_lot_labels
from core.ledger_metrics import performance_from_ledger
from core.ledger_store import load_ledger
from core.order_rules import RuleSnapshot, assess_limit_order
from core.research_run import run_research
from scripts.audit_v5_exits import _json, audit


class CashDistributionTests(unittest.TestCase):
    def setUp(self):
        self.entry = datetime(2026, 10, 30, 14, 50)
        self.paid = datetime(2026, 11, 2, 9, 25)
        self.is_session = lambda day: day.weekday() < 5
        self.evidence = {'record_date': self.entry.date(), 'ex_date': self.paid.date(),
                         'net_per_share': Decimal('.10'), 'available_at': self.paid,
                         'source': 'synthetic broker evidence'}

    def test_t1_sell_dividend_is_in_equity_and_label_and_survives_restore(self):
        def order_and_quote(order_id, side, at, price):
            order = Order(order_id, '600000', side, at, price, at, price, 100)
            quote_time = at + timedelta(seconds=1)
            quote = {'code': order.code, 'time': quote_time, 'available_at': quote_time,
                     ('ask_price' if side == 'buy' else 'bid_price'): price,
                     ('ask_shares' if side == 'buy' else 'bid_shares'): 100}
            rules = RuleSnapshot(order.code, at, 'synthetic', False, Decimal('9'), Decimal('11'),
                                 Decimal('.01'), 100, 100)
            return [{'type': 'order', 'time': at, 'order': order},
                    {'type': 'quote', 'time': quote_time, 'quote': quote,
                     'orders': [{'order_id': order_id, 'rule_evidence': assess_limit_order(order, rules)}]}]

        close1 = self.entry.replace(hour=15, minute=0)
        close2 = self.paid.replace(hour=15, minute=0)
        events = order_and_quote('buy', 'buy', self.entry, Decimal('10')) + [
            {'type': 'mark', 'time': close1, 'prices': {'600000': {'price': '10', 'source': 'synthetic',
              'market_time': close1, 'available_at': close1}}},
            {'type': 'cash_distribution', 'time': self.paid, 'code': '600000', **self.evidence},
        ] + order_and_quote('sell', 'sell', self.paid.replace(hour=10, minute=0), Decimal('9.90')) + [
            {'type': 'mark', 'time': close2, 'prices': {}},
        ]
        meta = {'data_source': 'synthetic', 'data_hash': 'fixture', 'strategy_version': 'test',
                'execution_model': 'quote', 'cost_model': 'fixed 5'}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'ledger.db'
            metrics = run_research(events, 10000, self.is_session, lambda *_: 5,
                                   db_path=path, run_id='test', metadata=meta,
                                   risk_for_order=lambda *_: [])
            ledger = load_ledger(path, 'test', self.is_session)
            self.assertEqual(metrics, performance_from_ledger(ledger))
            self.assertEqual(metrics['net_cash_distributions'], 10.0)
            self.assertEqual([row['equity'] for row in ledger.marks], [Decimal(9995), Decimal(9990)])
            self.assertEqual(ledger.closed_lots[0]['net_pnl'], Decimal(-10))
            labels = closed_lot_labels(ledger, self.is_session)['labels']
            self.assertEqual(labels[0]['exit_status'], 't1')
            self.assertAlmostEqual(labels[0]['net_return'], -10 / 1005)
            report = json.loads(json.dumps(audit(path, 'test'), default=_json))
            self.assertEqual(report['cash_distributions'][0]['total'], '10.00')
            self.assertEqual(Decimal(report['allocations'][0]['net_pnl']), Decimal(-20))

    def test_requires_usable_cash_on_next_trading_day_and_prevents_double_credit(self):
        ledger = ExecutionLedger(1000, is_trading_day=self.is_session)
        with self.assertRaises(ValueError):
            ledger.credit_cash_distribution('600000', self.paid, **{
                **self.evidence, 'available_at': self.paid + timedelta(seconds=1)})
        with self.assertRaisesRegex(ValueError, '首个交易日'):
            late = self.paid + timedelta(days=1)
            ledger.credit_cash_distribution('600000', late, **{**self.evidence, 'ex_date': late.date()})
        ledger.credit_cash_distribution('600000', self.paid, **self.evidence)
        self.assertEqual(ledger.cash, Decimal(1000))
        self.assertEqual(ledger.cash_distributions[0]['quantity'], 0)
        with self.assertRaisesRegex(ValueError, '已记录'):
            ledger.credit_cash_distribution('600000', self.paid, **self.evidence)
