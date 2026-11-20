import unittest
from datetime import datetime, timedelta
from decimal import Decimal

from core.execution_ledger import ExecutionLedger, Order


class ExecutionLedgerTests(unittest.TestCase):
    def test_partial_fill_t1_and_cash(self):
        t = datetime(2026, 11, 10, 14, 50)
        from core.ashare_session import sh_sz_cancel_allowed
        ledger = ExecutionLedger('10000', is_trading_day=lambda d: d.weekday() < 5, can_cancel=sh_sz_cancel_allowed)
        ledger.submit(Order('b', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 200))
        ledger.fill('b', t, 10, 100, 5)
        ledger.cancel('b', t)
        self.assertEqual(ledger.orders['b'].remaining, 100)
        self.assertEqual(ledger.cash, Decimal('8995'))
        self.assertEqual(ledger.equity({'600000': '10'}), Decimal('9995'))
        with self.assertRaises(ValueError):
            ledger.equity({})
        ledger.submit(Order('s', '600000', 'sell', t, Decimal('10'), t, Decimal('9'), 100, 'time_stop'))
        with self.assertRaises(ValueError):
            ledger.fill('s', t, 10, 100, 5)
        with self.assertRaises(ValueError):
            ledger.fill('s', t + timedelta(days=1), 10, 100, 5)
        next_day = t + timedelta(days=1)
        ledger.submit(Order('s_next', '600000', 'sell', next_day, Decimal('10'), next_day, Decimal('9'), 100, 'time_stop'))
        ledger.fill('s_next', next_day, 10, 100, 5)
        self.assertEqual(ledger.cash, Decimal('9990'))
        self.assertEqual(ledger.orders['s_next'].fills[0]['realized_pnl'], Decimal('-10'))
        self.assertEqual(ledger.closed_lots[0]['net_pnl'], Decimal('-10'))

    def test_rejected_fills_do_not_change_cash(self):
        t = datetime(2026, 11, 10, 14, 50)
        ledger = ExecutionLedger(1000, is_trading_day=lambda d: d.weekday() < 5)
        ledger.submit(Order('b', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 100))
        with self.assertRaises(ValueError):
            ledger.fill('b', t, 11, 100, 0)
        with self.assertRaises(ValueError):
            ledger.fill('b', t, 10, 101, 0)
        self.assertEqual(ledger.cash, Decimal('1000'))
        self.assertEqual(ledger.orders['b'].remaining, 100)

    def test_events_cannot_be_backdated(self):
        t = datetime(2026, 11, 10, 14, 50)
        ledger = ExecutionLedger(10000, is_trading_day=lambda d: d.weekday() < 5)
        ledger.submit(Order('b', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 100))
        ledger.fill('b', t + timedelta(minutes=1), 10, 100, 5)
        with self.assertRaises(ValueError):
            ledger.submit(Order('s', '600000', 'sell', t, Decimal('10'), t, Decimal('9'), 100))

    def test_unknown_calendar_and_nontrading_day_reject_fills(self):
        t = datetime(2026, 11, 14, 14, 50)  # Saturday
        for check in (None, lambda d: d.weekday() < 5):
            ledger = ExecutionLedger(10000, is_trading_day=check)
            ledger.submit(Order('b', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 100))
            with self.assertRaises(ValueError):
                ledger.fill('b', t, 10, 100, 5)
            self.assertEqual(ledger.cash, Decimal('10000'))

    def test_partial_exits_form_one_closed_lot(self):
        from core.ledger_metrics import closed_lot_metrics
        t = datetime(2026, 11, 10, 14, 50)
        ledger = ExecutionLedger(10000, is_trading_day=lambda d: True)
        ledger.submit(Order('b', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 100))
        ledger.fill('b', t, 10, 100, 5)
        t2 = t + timedelta(days=1)
        ledger.submit(Order('s', '600000', 'sell', t2, Decimal('11'), t2, Decimal('10'), 100))
        ledger.fill('s', t2, 11, 40, 2)
        self.assertEqual(closed_lot_metrics(ledger)['closed_lots'], 0)
        ledger.fill('s', t2, 11, 60, 3)
        self.assertEqual(ledger.closed_lots[0]['net_pnl'], Decimal('90'))
        self.assertEqual(closed_lot_metrics(ledger)['win_rate'], 1.0)

    def test_closing_auction_rejects_cancellation(self):
        from core.ashare_session import sh_sz_cancel_allowed
        t = datetime(2026, 11, 10, 14, 56)
        ledger = ExecutionLedger(10000, is_trading_day=lambda d: True, can_cancel=sh_sz_cancel_allowed)
        ledger.submit(Order('b', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 100))
        with self.assertRaises(ValueError):
            ledger.cancel('b', t + timedelta(minutes=1))
        self.assertIsNone(ledger.orders['b'].canceled_at)
