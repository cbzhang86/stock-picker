import unittest
import tempfile
import pandas as pd
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from core.execution_ledger import ExecutionLedger, Order
from core.ledger_labels_v5 import closed_lot_labels, buy_order_cohort
from core.ledger_store import save_ledger, load_ledger
from core.factor_research_v5 import factor_diagnostics


class LedgerLabelTests(unittest.TestCase):
    def test_cohort_preserves_unfilled_and_open_and_weights_closed_fills(self):
        t = datetime(2026, 11, 10, 14, 50)
        ledger = ExecutionLedger(10000, is_trading_day=lambda day: True)
        ledger.submit(Order('partial', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 300))
        ledger.fill('partial', t, 10, 100, 5)
        t_next = t + timedelta(seconds=1)
        ledger.fill('partial', t_next, 9, 100, 1)
        ledger.submit(Order('open', '000001', 'buy', t, Decimal('10'), t_next, Decimal('10'), 100))
        ledger.fill('open', t_next, 10, 100, 5)
        ledger.submit(Order('unfilled', '000002', 'buy', t, Decimal('10'), t_next, Decimal('10'), 100))
        before = {row['order_id']: row for row in buy_order_cohort(ledger, lambda day: True)}
        self.assertFalse(before['partial']['order_terminal'])
        self.assertIsNone(before['partial']['net_return'])
        self.assertEqual(before['unfilled']['status'], 'unfilled')
        self.assertIsNone(before['unfilled']['net_return'])
        t1 = t + timedelta(days=1)
        ledger.submit(Order('sell', '600000', 'sell', t1, Decimal('11'), t1, Decimal('11'), 200))
        ledger.fill('sell', t1, 11, 200, 5)
        after = {row['order_id']: row for row in buy_order_cohort(ledger, lambda day: True)}
        self.assertEqual(after['partial']['status'], 'partially_filled_closed')
        self.assertEqual(after['partial']['unfilled_quantity'], 100)
        self.assertAlmostEqual(after['partial']['net_return'], 289 / 1906)
        self.assertEqual(after['partial']['label_available_at'], t1)
        self.assertEqual(after['open']['status'], 'open')
        self.assertEqual(after['open']['open_quantity'], 100)
        self.assertIsNone(after['open']['net_return'])
        self.assertTrue(after['unfilled']['order_terminal'])
        panel = []
        for index, row in enumerate(after.values()):
            panel.append({**row, 'feature_available_at': t, 'factor': index})
        for index in range(3):
            panel.append({'code': f'new{index}', 'signal_time': t1, 'feature_available_at': t1,
                          'label_end': t1 + timedelta(days=1), 'label_available_at': t1 + timedelta(days=1),
                          'net_return': index / 100, 'factor': index})
        diagnostics = factor_diagnostics(pd.DataFrame(panel), ['factor'], as_of=t1 + timedelta(days=2),
                                         min_cross_section=3)
        self.assertEqual(diagnostics['incomplete_cohort_days_excluded'], 1)
        self.assertEqual(diagnostics['mature_labels_excluded_with_incomplete_cohort'], 1)
        self.assertEqual(diagnostics['summary'].iloc[0]['valid_days'], 1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'ledger.db'
            save_ledger(path, 'cohort', ledger)
            restored = load_ledger(path, 'cohort', lambda day: True)
            self.assertEqual(buy_order_cohort(restored, lambda day: True), list(after.values()))

    def test_only_closed_lots_produce_cost_inclusive_t1_labels(self):
        t = datetime(2026, 11, 10, 14, 50)
        ledger = ExecutionLedger(10000, is_trading_day=lambda day: True)
        ledger.submit(Order('buy', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 100))
        ledger.fill('buy', t, 10, 100, 5)
        self.assertEqual(closed_lot_labels(ledger, lambda day: True)['open_lots_excluded'], 1)
        ledger.submit(Order('unfilled', '000001', 'buy', t, Decimal('10'), t, Decimal('10'), 100))
        sell_at = t + timedelta(days=1)
        ledger.submit(Order('sell', '600000', 'sell', sell_at, Decimal('11'), sell_at, Decimal('11'), 100))
        ledger.fill('sell', sell_at, 11, 100, 5)
        result = closed_lot_labels(ledger, lambda day: True)
        self.assertEqual(result['open_lots_excluded'], 0)
        self.assertEqual(result['unfilled_buy_orders_excluded'], 1)
        label = result['labels'][0]
        self.assertEqual(label['exit_status'], 't1')
        self.assertAlmostEqual(label['net_return'], 90 / 1005)
        self.assertEqual(label['label_available_at'], sell_at)
