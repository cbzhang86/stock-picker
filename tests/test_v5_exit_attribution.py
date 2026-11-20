import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from core.execution_ledger import ExecutionLedger, Order
from core.exit_attribution_v5 import exit_attribution
from core.ledger_labels_v5 import buy_order_cohort
from core.ledger_store import load_ledger, save_ledger


class ExitAttributionTests(unittest.TestCase):
    def test_fifo_partial_exits_and_recovery_preserve_reasons(self):
        start = datetime(2026, 11, 10, 14, 50)
        ledger = ExecutionLedger(10000, is_trading_day=lambda day: True)
        ledger.submit(Order('buy1', '600000', 'buy', start, Decimal('10'), start, Decimal('10'), 100))
        ledger.fill('buy1', start, 10, 100, 5)
        later = start + timedelta(seconds=1)
        ledger.submit(Order('buy2', '600000', 'buy', later, Decimal('9'), later, Decimal('9'), 100))
        ledger.fill('buy2', later, 9, 100, 5)
        t1 = start + timedelta(days=1)
        ledger.submit(Order('sell1', '600000', 'sell', t1, Decimal('11'), t1, Decimal('11'), 150,
                            exit_reason='次日退出'))
        ledger.fill('sell1', t1, 11, 150, 5)
        t2 = t1 + timedelta(days=1)
        ledger.submit(Order('sell2', '600000', 'sell', t2, Decimal('10'), t2, Decimal('10'), 100,
                            exit_reason='延后退出'))
        ledger.fill('sell2', t2, 10, 50, 5)
        result = exit_attribution(ledger)
        self.assertEqual([(x['buy_order_id'], x['sell_order_id'], x['quantity'], x['exit_reason'])
                          for x in result['allocations']],
                         [('buy1', 'sell1', 100, '次日退出'), ('buy2', 'sell1', 50, '次日退出'),
                          ('buy2', 'sell2', 50, '延后退出')])
        self.assertEqual(result['unfilled_sell_orders'][0]['remaining'], 50)
        self.assertAlmostEqual(sum((x['net_pnl'] for x in result['allocations']), Decimal(0)),
                               sum((x['net_pnl'] for x in ledger.closed_lots), Decimal(0)), places=8)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'ledger.db'
            save_ledger(path, 'fixture', ledger)
            self.assertEqual(exit_attribution(load_ledger(path, 'fixture', lambda day: True)), result)
            from scripts.audit_v5_exits import audit
            report = audit(path, 'fixture')
            self.assertEqual(report['allocations'], result['allocations'])
            self.assertEqual(report['missing_exit_reason_allocations'], 0)

    def test_restored_same_timestamp_fills_keep_fifo_and_labels(self):
        buy = datetime(2026, 11, 10, 14, 50)
        sell = buy + timedelta(days=1)
        calendar = lambda day: day.weekday() < 5
        ledger = ExecutionLedger(10000, is_trading_day=calendar)
        for oid, price in (('a-buy', 9), ('z-buy', 10)):
            ledger.submit(Order(oid, '600000', 'buy', buy, price, buy, price, 100))
        ledger.fill('z-buy', buy, 10, 100, 5)
        ledger.fill('a-buy', buy, 9, 100, 5)
        for oid, price in (('a-sell', 8), ('z-sell', 11)):
            ledger.submit(Order(oid, '600000', 'sell', sell, price, sell, price, 100, '次日退出'))
        ledger.fill('z-sell', sell, 11, 100, 5)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'ledger.db'
            save_ledger(path, 'partial', ledger)
            restored = load_ledger(path, 'partial', calendar)
            restored.fill('a-sell', sell, 8, 100, 5)
            self.assertEqual(restored.orders['a-sell'].fills[0]['event_sequence'], 3)
            save_ledger(path, 'complete', restored)
            restored = load_ledger(path, 'complete', calendar)
            result = exit_attribution(restored)
            self.assertEqual([(x['buy_order_id'], x['sell_order_id'], x['net_pnl'])
                              for x in result['allocations']],
                             [('z-buy', 'z-sell', Decimal(90)), ('a-buy', 'a-sell', Decimal(-110))])
            returns = {item['order_id']: item['net_return'] for item in buy_order_cohort(restored, calendar)}
            self.assertAlmostEqual(returns['z-buy'], 90 / 1005)
            self.assertAlmostEqual(returns['a-buy'], -110 / 905)

            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('ALTER TABLE ledger_fills_v5 DROP COLUMN event_sequence')
                conn.execute('ALTER TABLE ledger_open_lots_v5 DROP COLUMN entry_fill_event_sequence')
                conn.execute('ALTER TABLE ledger_closed_lots_v5 DROP COLUMN entry_fill_event_sequence')
            legacy = load_ledger(path, 'complete', calendar)
            with self.assertRaisesRegex(ValueError, '无法还原先后顺序'):
                buy_order_cohort(legacy, calendar)
            save_ledger(path, 'new', restored)
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute('SELECT COUNT(event_sequence) FROM ledger_fills_v5 '
                                              'WHERE run_id=?', ('complete',)).fetchone()[0], 0)

    def test_rejects_duplicate_sequence_and_mismatched_ledger(self):
        t = datetime(2026, 11, 10, 14, 50)
        ledger = ExecutionLedger(10000, is_trading_day=lambda day: True)
        for oid in ('a', 'b'):
            ledger.submit(Order(oid, '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 100))
            ledger.fill(oid, t, 10, 100, 5)
        ledger.orders['b'].fills[0]['event_sequence'] = 0
        with self.assertRaisesRegex(ValueError, '成交事件序号重复或无效'):
            exit_attribution(ledger)
        ledger.orders['b'].fills[0]['event_sequence'] = 1
        ledger.orders['b'].fills[0]['time'] += timedelta(seconds=1)
        with self.assertRaisesRegex(ValueError, '持仓记录与账本不一致'):
            exit_attribution(ledger)

    def test_partial_exit_retains_open_lot_and_missing_reason(self):
        t = datetime(2026, 11, 10, 14, 50)
        ledger = ExecutionLedger(10000, is_trading_day=lambda day: True)
        ledger.submit(Order('buy', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 200))
        ledger.fill('buy', t, 10, 200, 5)
        sell_time = t + timedelta(days=1)
        ledger.submit(Order('sell', '600000', 'sell', sell_time, Decimal('11'), sell_time,
                            Decimal('11'), 100))
        ledger.fill('sell', sell_time, 11, 100, 5)
        report = exit_attribution(ledger)
        self.assertEqual(report['allocations'][0]['quantity'], 100)
        self.assertIsNone(report['allocations'][0]['exit_reason'])
        self.assertEqual(ledger.lots['600000'][0]['quantity'], 100)
