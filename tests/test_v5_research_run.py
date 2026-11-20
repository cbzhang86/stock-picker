import sqlite3
import json
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from core.execution_ledger import Order
from core.research_run import run_research, event_digest
from core.order_rules import RuleSnapshot, assess_limit_order


class ResearchRunTests(unittest.TestCase):
    def test_replay_metrics_and_ledger_share_one_execution_record(self):
        t = datetime(2026, 11, 10, 14, 50)
        order = Order('o', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 100)
        quote = {'time': t + timedelta(seconds=1), 'available_at': t + timedelta(seconds=1),
                 'code': '600000', 'ask_price': 10, 'ask_shares': 100}
        events = [{'type': 'order', 'time': t, 'order': order},
                  {'type': 'quote', 'time': quote['time'], 'quote': quote,
                   'orders': [{'order_id': 'o', 'rule_evidence': assess_limit_order(order,
                               RuleSnapshot('600000', t, 'test', False, Decimal('9'), Decimal('11'), Decimal('.01'), 100, 100))}]},
                  {'type': 'mark', 'time': t + timedelta(minutes=10), 'prices': {'600000': {'price': 10, 'market_time': t + timedelta(minutes=10), 'available_at': t + timedelta(minutes=10), 'source': 'test'}}}]
        metadata = {'data_source': 'synthetic test', 'data_hash': 'fixture', 'strategy_version': 'test',
                    'execution_model': 'level-one upper bound', 'cost_model': 'fixed test'}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'ledger.db'
            result = run_research(events, 10000, lambda d: True, lambda oid, qty, price: 5,
                                  db_path=path, run_id='r', metadata=metadata,
                                  risk_for_order=lambda ledger, order, event: [])
            self.assertEqual(result['fees'], 5)
            self.assertAlmostEqual(result['total_return'], -0.0005)
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute('select fee from ledger_fills_v5').fetchone()[0], '5')
                self.assertEqual(conn.execute('select equity from ledger_marks_v5').fetchone()[0], '9995')
                recorded = json.loads(conn.execute('select metadata from ledger_runs_v5').fetchone()[0])
                self.assertEqual(recorded['events_sha256'], event_digest(events))
                altered = list(events) + [{'type': 'cancel', 'time': t, 'order_id': 'o'}]
                self.assertNotEqual(recorded['events_sha256'], event_digest(altered))
            with self.assertRaises(ValueError):
                run_research(events, 10000, lambda d: True, lambda oid, qty, price: 5,
                             db_path=path, run_id='bad', metadata={**metadata, 'events_sha256': 'bad'},
                             risk_for_order=lambda ledger, order, event: [])
