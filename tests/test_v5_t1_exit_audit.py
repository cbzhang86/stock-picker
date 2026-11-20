import unittest
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from core.execution_ledger import ExecutionLedger, Order
from core.t1_exit_audit_v5 import audit_closed_lot_exits, audit_open_lots_t1, audit_t1_discipline, index_session_halts


class T1ExitAuditTests(unittest.TestCase):
    def test_halt_cannot_be_inferred_from_an_intraday_or_late_record(self):
        base = {'code': '600000', 'date': '2026-11-16', 'known_by': '2026-11-15T20:00:00',
                'scope': 'full_session', 'source': 'https://example.com/notice'}
        for altered in ({'scope': 'morning'}, {'known_by': '2026-11-16T09:16:00'}, {'source': 'unknown'}):
            with self.subTest(altered=altered), self.assertRaises(ValueError):
                index_session_halts([{**base, **altered}], lambda day: True)
        with self.assertRaisesRegex(ValueError, '必须唯一'):
            index_session_halts([base, base], lambda day: True)

    def test_exit_audit_counts_partial_t1_and_late_sales_and_flags_missing_attempt(self):
        def calendar(day):
            return day.weekday() < 5

        ledger = ExecutionLedger(10000, is_trading_day=calendar)

        def place(oid, code, side, at, qty, filled=0):
            p = Decimal('10')
            ledger.submit(Order(oid, code, side, at, p, at, p, qty, exit_reason='fixture' if side == 'sell' else ''))
            if filled:
                ledger.fill(oid, at, p, filled, 0)

        friday = datetime(2026, 11, 13, 14, 50)
        monday = datetime(2026, 11, 16, 10)
        tuesday = datetime(2026, 11, 17, 10)
        place('buy-a', '600000', 'buy', friday, 200, 200)
        place('buy-b', '600001', 'buy', friday, 100, 100)
        self.assertFalse(audit_t1_discipline(ledger, calendar)['cohorts'][1]['missing_t1_sell_attempt'])
        place('sell-a', '600000', 'sell', monday, 200, 100)
        place('auction-b', '600001', 'sell', monday.replace(hour=14, minute=57), 100)
        self.assertFalse(audit_t1_discipline(ledger, calendar)['cohorts'][1]['missing_t1_sell_attempt'])
        place('late-a', '600000', 'sell', tuesday, 50, 50)
        a, b = audit_t1_discipline(ledger, calendar)['cohorts']
        self.assertEqual(a['t1_date'], monday.date())
        self.assertEqual((a['t1_sold_shares'], a['late_sold_shares'], a['open_shares']), (100, 50, 50))
        self.assertEqual([row['order_id'] for row in a['t1_sell_attempts']], ['sell-a'])
        self.assertTrue(b['missing_t1_sell_attempt'])
        self.assertEqual(b['open_shares'], 100)
        self.assertEqual(b['t1_sell_attempts'], [])

    def test_open_lots_remain_visible_during_and_after_t1(self):
        entry = datetime(2026, 11, 13, 14, 50)
        ledger = SimpleNamespace(_last_event=entry,
                                 lots={'600000': [{'entry_time': entry, 'quantity': 40}]})
        calendar = lambda day: day.weekday() < 5
        self.assertEqual(audit_open_lots_t1(ledger, calendar)[0]['status'], 'before_t1')
        ledger._last_event = datetime(2026, 11, 16, 10)
        row = audit_open_lots_t1(ledger, calendar)[0]
        self.assertEqual(row['status'], 't1_session')
        self.assertEqual(row['open_quantity'], 40)
        self.assertEqual(row['trading_sessions'], 1)
        ledger._last_event = datetime(2026, 11, 16, 15)
        self.assertEqual(audit_open_lots_t1(ledger, calendar)[0]['status'], 't1_elapsed_open')
        ledger._last_event = datetime(2026, 11, 17, 10)
        self.assertEqual(audit_open_lots_t1(ledger, calendar)[0]['trading_sessions'], 2)
        with self.assertRaises(ValueError):
            audit_open_lots_t1(ledger, lambda day: None)

    def test_retry_review_skips_documented_halt_days(self):
        def calendar(day):
            return day.weekday() < 5

        buy = datetime(2026, 11, 13, 14, 50)
        retry = datetime(2026, 11, 18, 10)
        ledger = ExecutionLedger(10000, is_trading_day=calendar)
        ledger.submit(Order('buy', '600000', 'buy', buy, 10, buy, 10, 100))
        ledger.fill('buy', buy, 10, 100, 5)
        halts = index_session_halts([
            {'code': '600000', 'date': day, 'known_by': '2026-11-16T08:00:00', 'scope': 'full_session',
             'source': 'https://example.com/halt-fixture'} for day in ('2026-11-16', '2026-11-17')], calendar)
        ledger.submit(Order('retry', '600000', 'sell', retry, 10, retry, 10, 100, '停牌后尝试退出'))
        ledger.fill('retry', retry, 10, 50, 5)
        ledger.submit(Order('after-close', '000001', 'buy', retry.replace(hour=15), 10, retry.replace(hour=15), 10, 100))
        row = audit_t1_discipline(ledger, calendar, session_halts=halts)['cohorts'][0]
        self.assertEqual(row['t1_date'].isoformat(), '2026-11-16')
        self.assertEqual(row['post_halt_review_date'], retry.date())
        self.assertFalse(row['missing_post_halt_sell_attempt'])
        self.assertEqual([item['order_id'] for item in row['post_halt_sell_attempts']], ['retry'])
        self.assertEqual((row['t1_sold_shares'], row['late_sold_shares'], row['open_shares']), (0, 50, 50))

    def test_weekend_is_not_a_trading_day_and_open_lots_remain_open(self):
        ledger = SimpleNamespace(closed_lots=[{'code': '600000', 'entry_time': datetime(2026, 11, 13, 14, 50),
                    'exit_time': datetime(2026, 11, 16, 10), 'net_pnl': 2}],
                    lots={'000001': [{'quantity': 100}]})
        result = audit_closed_lot_exits(ledger, lambda d: d.weekday() < 5)
        self.assertEqual(result['closed_lots'][0]['status'], 't1')
        self.assertEqual(result['open_lots'], 1)
        ledger.closed_lots[0]['exit_time'] = datetime(2026, 11, 17, 10)
        self.assertEqual(audit_closed_lot_exits(ledger, lambda d: d.weekday() < 5)['closed_lots'][0]['status'], 'delayed')
        with self.assertRaises(ValueError):
            audit_closed_lot_exits(ledger, lambda d: None)
