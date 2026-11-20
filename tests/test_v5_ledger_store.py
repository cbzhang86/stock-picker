import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from core.execution_ledger import ExecutionLedger, Order
from core.ledger_store import save_ledger, load_ledger


class LedgerStoreTests(unittest.TestCase):
    def test_snapshot_records_partial_order_and_rejects_duplicate_run(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'ledger.db'
            t = datetime(2026, 11, 10, 14, 50)
            from core.ashare_session import sh_sz_cancel_allowed
            ledger = ExecutionLedger('10000', is_trading_day=lambda d: d.weekday() < 5, can_cancel=sh_sz_cancel_allowed)
            ledger.submit(Order('o1', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 200))
            ledger.fill('o1', t, '10', 100, '5')
            ledger.cancel('o1', t)
            save_ledger(path, 'run1', ledger)
            with self.assertRaises(sqlite3.IntegrityError):
                save_ledger(path, 'run1', ledger)
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute('select remaining from ledger_orders_v5').fetchone()[0], 100)
                self.assertEqual(conn.execute('select count(*) from ledger_fills_v5').fetchone()[0], 1)
                self.assertEqual(conn.execute('select cash from ledger_runs_v5').fetchone()[0], '8995')
                self.assertEqual(conn.execute('select quantity,cost from ledger_open_lots_v5').fetchone(), (100, '1005'))
                # A snapshot saved before cash distribution support remains readable.
                conn.execute('DROP TABLE ledger_cash_distributions_v5')
                conn.execute('ALTER TABLE ledger_fills_v5 DROP COLUMN quote_source')
                conn.execute('ALTER TABLE ledger_fills_v5 DROP COLUMN quote_depth_unit')
            restored = load_ledger(path, 'run1', lambda d: True)
            self.assertEqual(restored.cash, ledger.cash)
            self.assertEqual(restored.orders['o1'].remaining, 100)
            sell_time = t + timedelta(days=1)
            restored.submit(Order('s', '600000', 'sell', sell_time, Decimal('11'), sell_time, Decimal('10'), 100))
            restored.fill('s', sell_time, 11, 100, 5)
            self.assertEqual(restored.closed_lots[0]['net_pnl'], Decimal('90'))
            save_ledger(path, 'run2', restored)
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute('select quote_source,quote_depth_unit from ledger_fills_v5 '
                                              'where run_id=?', ('run1',)).fetchone(), (None, None))

    def test_refuses_existing_unrelated_database(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'existing.db'
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('create table legacy (value text)')
                conn.execute("insert into legacy values ('keep')")
            with self.assertRaises(ValueError):
                save_ledger(path, 'run1', ExecutionLedger(100))
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute('select value from legacy').fetchone()[0], 'keep')
