import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from core.ledger_breakdown_v5 import ledger_return_breakdown


class LedgerBreakdownTests(unittest.TestCase):
    def test_every_daily_return_is_grouped_without_future_regime(self):
        start = datetime(2026, 1, 5, 15)
        ledger = SimpleNamespace(initial_cash=100, orders={}, closed_lots=[], _is_trading_day=lambda day: True,
            marks=[{'time': start, 'equity': 101},
            {'time': start + timedelta(days=1), 'equity': 99}])
        regimes = [{'decision_time': mark['time']-timedelta(minutes=10),
                    'available_at': mark['time']-timedelta(minutes=11),
                    'regime': name, 'source': 'fixture'}
                   for mark, name in zip(ledger.marks, ['up', 'down'])]
        report = ledger_return_breakdown(ledger, regimes, is_trading_day=lambda day: True)
        annual = next(x for x in report if x['dimension'] == 'year')
        self.assertEqual(annual['days'], 2)
        self.assertEqual(annual['positive_day_fraction'], .5)
        ledger.orders['late'] = SimpleNamespace(submitted_at=start + timedelta(days=2), fills=[], canceled_at=None)
        with self.assertRaisesRegex(ValueError, '末次估值'):
            ledger_return_breakdown(ledger, regimes, is_trading_day=lambda day: True)
        ledger.orders = {}
        regimes[0]['available_at'] = start
        with self.assertRaises(ValueError):
            ledger_return_breakdown(ledger, regimes, is_trading_day=lambda day: True)
        regimes[0]['available_at'] = start
        regimes[0]['decision_time'] = start + timedelta(minutes=1)
        with self.assertRaises(ValueError):
            ledger_return_breakdown(ledger, regimes, is_trading_day=lambda day: True)

    def test_missing_trading_day_rejected(self):
        start = datetime(2026, 1, 5, 15)
        marks = [{'time': start + timedelta(days=i), 'equity': 100} for i in (0, 2)]
        ledger = SimpleNamespace(initial_cash=100, marks=marks, orders={}, closed_lots=[], _is_trading_day=lambda day: True)
        regimes = [{'decision_time': m['time']-timedelta(minutes=10),
                    'available_at': m['time']-timedelta(minutes=11),
                    'regime': 'test', 'source': 'fixture'} for m in marks]
        with self.assertRaises(ValueError):
            ledger_return_breakdown(ledger, regimes, is_trading_day=lambda day: True)
