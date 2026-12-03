import tempfile
import json
import sqlite3
from contextlib import closing
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from core.execution_ledger import Order
from core.execution_costs_v5 import OrderFeeAccumulator
from core.execution_evidence_v5 import audit_execution_evidence
from core.ledger_metrics import performance_from_ledger
from core.ledger_store import load_ledger
from core.order_rules import RuleSnapshot, assess_limit_order
from core.replay_inputs_v5 import quote_event_from_observation
from core.research_run import audit_research_cohort, run_research
from core.signal_order_v5 import order_event_from_signal
from core.quote_replay import replay
from core.t1_exit_audit_v5 import audit_closed_lot_exits


class SignalToLedgerTests(unittest.TestCase):
    def test_unfilled_next_day_exit_remains_open_until_new_order_fills(self):
        t = datetime(2026, 11, 10, 14, 50)
        t1 = datetime(2026, 11, 11, 10)
        t2 = datetime(2026, 11, 12, 10)
        buy = Order('buy', '600000', 'buy', t, Decimal('10'), t, Decimal('10'), 100)
        first_sell = Order('sell1', '600000', 'sell', t1, Decimal('9'), t1, Decimal('9'), 100)
        retry_sell = Order('sell2', '600000', 'sell', t2, Decimal('9'), t2, Decimal('9'), 100)
        def event(order, bid, ask, qty):
            time = order.submitted_at + timedelta(seconds=1)
            rules = RuleSnapshot(order.code, order.submitted_at, 'fixture', False,
                                 Decimal('8'), Decimal('11'), Decimal('.01'), 100, 100)
            observation = {'code': order.code, 'source_time': time.strftime('%Y%m%d%H%M%S'),
                           'received_at': time, 'source': 'fixture', 'depth_unit': 'shares',
                           'bid1_price': bid, 'bid1_qty_raw': qty,
                           'ask1_price': ask, 'ask1_qty_raw': 100}
            return quote_event_from_observation(
                observation, [{'order_id': order.order_id, 'rule_evidence': assess_limit_order(order, rules)}])
        events = [{'type': 'order', 'time': t, 'order': buy}, event(buy, 9.99, 10, 100),
                  {'type': 'order', 'time': t1, 'order': first_sell}, event(first_sell, 0, 9.1, 0),
                  {'type': 'order', 'time': t2, 'order': retry_sell}, event(retry_sell, 9, 9.1, 100)]
        ledger, _ = replay(events, 10000, lambda day: True, lambda oid, qty, price: 5,
                           risk_for_order=lambda ledger, order, event: [])
        self.assertEqual(ledger.orders['sell1'].remaining, 100)
        self.assertEqual(ledger.orders['sell1'].fills, [])
        self.assertEqual(ledger.orders['sell2'].remaining, 0)
        self.assertEqual(audit_closed_lot_exits(ledger, lambda day: True)['closed_lots'][0]['status'], 'delayed')
        self.assertEqual(ledger.closed_lots[0]['net_pnl'], Decimal('-110'))

    def test_long_signal_partial_market_evidence_and_next_day_exit(self):
        t = datetime(2026, 11, 10, 14, 50)
        signal = {'code': '600000', 'signal_time': t, 'price': 10,
                  'quote_time': t-timedelta(seconds=2), 'quote_available_at': t-timedelta(seconds=1),
                  'source': 'synthetic'}
        buy_event = order_event_from_signal(signal, order_id='buy', submitted_at=t, limit_price=10,
                                            quantity=100, is_trading_day=lambda d: True)
        buy = buy_event['order']
        sell_time = datetime(2026, 11, 11, 10)
        sell = Order('sell', '600000', 'sell', sell_time, Decimal('10.5'), sell_time, Decimal('10.5'), 100,
                     exit_reason='test_exit')
        def evidence(order):
            return assess_limit_order(order, RuleSnapshot(order.code, order.submitted_at, 'synthetic', False,
                                      Decimal('9'), Decimal('11'), Decimal('.01'), 100, 100))
        def quote(order, bid, ask):
            qt = order.submitted_at + timedelta(seconds=1)
            obs = {'code': order.code, 'source_time': qt.strftime('%Y%m%d%H%M%S'),
                   'received_at': (qt+timedelta(seconds=1)).isoformat(), 'source': 'synthetic',
                   'depth_unit': 'shares', 'bid1_price': bid, 'ask1_price': ask,
                   'bid1_qty_raw': 100, 'ask1_qty_raw': 100}
            return quote_event_from_observation(obs, [{'order_id': order.order_id, 'rule_evidence': evidence(order)}])
        close1 = datetime(2026, 11, 10, 15)
        close2 = datetime(2026, 11, 11, 15)
        events = [buy_event, quote(buy, '9.99', '10'),
                  {'type': 'mark', 'time': close1, 'prices': {'600000': {'price': 10, 'source': 'synthetic',
                   'market_time': close1, 'available_at': close1}}},
                  {'type': 'order', 'time': sell_time, 'order': sell}, quote(sell, '10.5', '10.51'),
                  {'type': 'mark', 'time': close2, 'prices': {}}]
        meta = {'data_source': 'synthetic test only', 'data_hash': 'fixture', 'strategy_version': 'test',
                'execution_model': 'displayed depth upper bound', 'cost_model': 'fixed 5 test'}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'ledger.db'
            signals = [{**signal, 'price': '10.00'}, {**signal, 'code': '000001'}]
            fees = {side: OrderFeeAccumulator(side, 0, 5, 0, 0) for side in ('buy', 'sell')}
            metrics = run_research(events, 10000, lambda day: True, fees,
                                   db_path=path, run_id='test', metadata=meta, signals=signals,
                                   risk_for_order=lambda ledger, order, event: [])
            restored = load_ledger(path, 'test', lambda day: True)
            self.assertEqual(restored.cash, Decimal('10040'))
            self.assertEqual(restored.closed_lots[0]['net_pnl'], Decimal('40'))
            self.assertEqual(restored.orders['sell'].exit_reason, 'test_exit')
            self.assertEqual(restored.orders['sell'].fills[0]['quote_source'], 'synthetic')
            self.assertEqual(restored.orders['sell'].fills[0]['quote_depth_unit'], 'shares')
            self.assertEqual(metrics, performance_from_ledger(restored))
            self.assertAlmostEqual(metrics['total_return'], 0.004)
            self.assertEqual(metrics['fees'], 10)
            before_audit = path.read_bytes()
            audit = audit_research_cohort(path, 'test', lambda day: True)
            self.assertEqual(path.read_bytes(), before_audit)
            self.assertEqual([row['status'] for row in audit['signals']], ['closed', 'not_submitted'])
            self.assertIsNone(audit['signals'][1]['net_return'])
            self.assertEqual(audit['closed_lot_exits'][0]['status'], 't1')
            self.assertEqual(audit['open_lot_exits'], [])
            self.assertEqual(audit['t1_discipline']['cohorts'][0]['t1_sold_shares'], 100)
            with closing(sqlite3.connect(path)) as conn:
                metadata = json.loads(conn.execute('select metadata from ledger_runs_v5').fetchone()[0])
                self.assertEqual(metadata['cost_schedule_v5'], {
                    'version': 1, 'commission_rate': '0', 'minimum_commission': '5',
                    'transfer_rate': '0', 'stamp_rate': '0'})
                self.assertEqual(metadata['signal_evidence'][0]['source'], 'synthetic')
                self.assertEqual(metadata['signal_evidence'][0]['quote_available_at'],
                                 (t-timedelta(seconds=1)).isoformat())
                self.assertEqual(audit_execution_evidence(restored, metadata, lambda day: True)['issues'], [])
                bad_costs = {**metadata, 'cost_schedule_v5': {
                    **metadata['cost_schedule_v5'], 'minimum_commission': '0'}}
                self.assertTrue(audit_execution_evidence(
                    restored, bad_costs, lambda day: True)['fills_without_fee_breakdown'])
            with self.assertRaisesRegex(ValueError, '费用费率'):
                run_research(events, 10000, lambda day: True,
                             {side: OrderFeeAccumulator(side, 0, minimum, 0, 0)
                              for side, minimum in (('buy', 5), ('sell', 6))},
                             db_path=path, run_id='bad_costs', metadata=meta, signals=signals,
                             risk_for_order=lambda ledger, order, event: [])
            with self.assertRaisesRegex(ValueError, '由研究回放生成'):
                run_research(events, 10000, lambda day: True,
                             {side: OrderFeeAccumulator(side, 0, 5, 0, 0)
                              for side in ('buy', 'sell')},
                             db_path=path, run_id='declared_costs',
                             metadata={**meta, 'cost_schedule_v5': metadata['cost_schedule_v5']},
                             signals=signals, risk_for_order=lambda ledger, order, event: [])
            altered = list(events)
            altered[0] = {**buy_event, 'signal_evidence': {**signal, 'price': 8}}
            with self.assertRaises(ValueError):
                run_research(altered, 10000, lambda day: True, lambda oid, qty, price: 5,
                             db_path=path, run_id='bad', metadata=meta,
                             risk_for_order=lambda ledger, order, event: [])
            for invalid_events, invalid_signals in [
                (events, signals[1:]),
                (events, signals + [signal]),
                (events, [{**signal, 'source': 'another source'}]),
                ([{key: value for key, value in buy_event.items() if key != 'signal_evidence'}, *events[1:]], signals),
            ]:
                with self.subTest(invalid_signals=invalid_signals), self.assertRaises(ValueError):
                    run_research(invalid_events, 10000, lambda day: True, lambda oid, qty, price: 5,
                                 db_path=path, run_id='bad', metadata=meta, signals=invalid_signals)
            outside_mark_dates = {**signal, **{key: signal[key] - timedelta(days=1) for key in
                                               ('signal_time', 'quote_time', 'quote_available_at')}}
            with self.assertRaisesRegex(ValueError, '信号日缺少对应估值'):
                run_research(events, 10000, lambda day: True, lambda oid, qty, price: 5, db_path=path,
                             run_id='bad', metadata=meta, signals=[*signals, outside_mark_dates],
                             risk_for_order=lambda ledger, order, event: [])
            with closing(sqlite3.connect(path)) as conn, conn:
                self.assertEqual(conn.execute('select count(*) from ledger_runs_v5').fetchone()[0], 1)
                first_mark = conn.execute('select equity from ledger_marks_v5 where sequence=0').fetchone()[0]
                conn.execute('update ledger_marks_v5 set equity=? where sequence=0', ('999999',))
            inflated = load_ledger(path, 'test', lambda day: True)
            self.assertTrue(any('组合净值与成交、现金及估值无法对账' in issue
                                for issue in audit_execution_evidence(inflated, metadata, lambda day: True)['issues']))
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('update ledger_marks_v5 set equity=? where sequence=0', (first_mark,))
                metadata['signal_cohort_v5']['records'].pop()
                conn.execute('update ledger_runs_v5 set metadata=?', (json.dumps(metadata),))
            with self.assertRaisesRegex(ValueError, '摘要不匹配'):
                audit_research_cohort(path, 'test', lambda day: True)

            # Keep the T+1 mark and quote-backed buy, but omit the exit altogether.
            no_exit_mark = {**events[-1], 'prices': {'600000': {'price': 10.50, 'source': 'synthetic',
                           'market_time': close2, 'available_at': close2}}}
            run_research([*events[:3], no_exit_mark], 10000, lambda day: True,
                         {'buy': OrderFeeAccumulator('buy', 0, 5, 0, 0)}, db_path=path, run_id='no_t1_exit',
                         metadata=meta, signals=signals, risk_for_order=lambda *args: [])
            unexited = load_ledger(path, 'no_t1_exit', lambda day: True)
            with closing(sqlite3.connect(path)) as conn:
                stored = json.loads(conn.execute('select metadata from ledger_runs_v5 where run_id=?',
                                                 ('no_t1_exit',)).fetchone()[0])
            evidence = audit_execution_evidence(unexited, stored, lambda day: True)
            self.assertEqual(evidence['orders_without_quote_evidence'], [])
            self.assertEqual(evidence['missing_t1_sell_attempts'], [{'code': '600000', 't1_date': '2026-11-11'}])

            halted = {'code': '600000', 'date': '2026-11-11', 'known_by': '2026-11-11T00:00:00',
                      'scope': 'full_session', 'source': 'https://example.com/halt-fixture'}
            # A halted stock has no new close. Carry forward the recorded prior basis.
            with self.assertRaisesRegex(ValueError, '不得提交当日收盘价格'):
                run_research([*events[:3], no_exit_mark], 10000, lambda day: True,
                             {'buy': OrderFeeAccumulator('buy', 0, 5, 0, 0)}, db_path=path, run_id='fake_close',
                             metadata=meta, signals=signals, risk_for_order=lambda *args: [], session_halts=[halted])
            halt_mark = {**no_exit_mark, 'prices': {}}
            run_research([*events[:-1], halt_mark], 10000, lambda day: True,
                         {'buy': OrderFeeAccumulator('buy', 0, 5, 0, 0)}, db_path=path, run_id='halted_t1',
                         metadata=meta, signals=signals, risk_for_order=lambda *args: [], session_halts=[halted])
            halted_ledger = load_ledger(path, 'halted_t1', lambda day: True)
            self.assertIn('全天停牌', halted_ledger.orders['sell'].rejected_reason)
            self.assertFalse(halted_ledger.orders['sell'].fills)
            self.assertEqual(halted_ledger.marks[0]['equity'], halted_ledger.marks[1]['equity'])
            stopped = audit_research_cohort(path, 'halted_t1', lambda day: True)['t1_discipline']['cohorts'][0]
            self.assertEqual((stopped['open_shares'], stopped['t1_sold_shares']), (100, 0))
            self.assertFalse(stopped['missing_t1_sell_attempt'])
            self.assertEqual(stopped['t1_halt_evidence'], halted)
            with closing(sqlite3.connect(path)) as conn, conn:
                stored = json.loads(conn.execute('select metadata from ledger_runs_v5 where run_id=?',
                                                 ('halted_t1',)).fetchone()[0])
                halted_evidence = audit_execution_evidence(halted_ledger, stored, lambda day: True)
                self.assertEqual(halted_evidence['issues'], [])
                self.assertEqual(halted_evidence['halt_valuation_marks'][0]['marked_at'], close2.isoformat())
                self.assertEqual(halted_evidence['halt_valuation_marks'][0]['observed_close_at'],
                                 halted_ledger.marks[0]['time'].isoformat())
                halted_ledger.marks[1]['price_evidence']['600000']['price'] += 1
                modified = audit_execution_evidence(halted_ledger, stored, lambda day: True)
                self.assertTrue(any('前一交易日证据不一致' in issue for issue in modified['issues']))
                stored['session_halts_v5']['records'][0]['known_by'] = '2026-11-11T09:00:00'
                conn.execute('update ledger_runs_v5 set metadata=? where run_id=?', (json.dumps(stored), 'halted_t1'))
            with self.assertRaisesRegex(ValueError, '停牌证据摘要不匹配'):
                audit_research_cohort(path, 'halted_t1', lambda day: True)

            close3 = close2 + timedelta(days=1)
            retry_mark = {**no_exit_mark, 'time': close3, 'prices': {'600000': {
                'price': 10.50, 'source': 'synthetic', 'market_time': close3, 'available_at': close3}}}
            run_research([*events[:3], halt_mark, retry_mark], 10000, lambda day: True,
                         {'buy': OrderFeeAccumulator('buy', 0, 5, 0, 0)}, db_path=path, run_id='no_post_halt_order',
                         metadata=meta, signals=signals, risk_for_order=lambda *args: [], session_halts=[halted])
            no_retry = load_ledger(path, 'no_post_halt_order', lambda day: True)
            with closing(sqlite3.connect(path)) as conn:
                stored = json.loads(conn.execute('select metadata from ledger_runs_v5 where run_id=?',
                                                 ('no_post_halt_order',)).fetchone()[0])
            self.assertEqual(audit_execution_evidence(no_retry, stored, lambda day: True)['missing_post_halt_sell_attempts'],
                             [{'code': '600000', 'review_date': '2026-11-12'}])

            known_before_entry = {**halted, 'known_by': '2026-11-10T14:49:00'}
            run_research([*events[:3], halt_mark], 10000, lambda day: True,
                         {}, db_path=path, run_id='known_before_entry', metadata=meta, signals=signals,
                         session_halts=[known_before_entry])
            rejected = load_ledger(path, 'known_before_entry', lambda day: True).orders['buy']
            self.assertIn('已知下一交易日全天停牌', rejected.rejected_reason)
            self.assertFalse(rejected.fills)

    def test_zero_depth_and_unobserved_orders_are_distinct_after_restore(self):
        t = datetime(2026, 11, 10, 14, 50)
        signal = {'code': '600000', 'signal_time': t, 'price': 10, 'source': 'fixture',
                  'quote_time': t-timedelta(seconds=2), 'quote_available_at': t-timedelta(seconds=1)}
        def run(path, identifier, use_quote):
            entry = order_event_from_signal(signal, order_id='buy', submitted_at=t, limit_price=10,
                                            quantity=100, is_trading_day=lambda day: True)
            order = entry['order']
            checked = assess_limit_order(order, RuleSnapshot(order.code, t, 'fixture', False,
                                          Decimal('9'), Decimal('11'), Decimal('.01'), 100, 100))
            quote_at = t+timedelta(seconds=1)
            quote = {'code': order.code, 'source_time': quote_at.strftime('%Y%m%d%H%M%S'),
                     'received_at': quote_at, 'source': 'fixture', 'depth_unit': 'shares',
                     'bid1_price': 10, 'bid1_qty_raw': 100, 'ask1_price': 0, 'ask1_qty_raw': 0}
            events = [entry, *([quote_event_from_observation(quote, [{'order_id': 'buy', 'rule_evidence': checked}])]
                                if use_quote else []), {'type': 'mark', 'time': t.replace(hour=15, minute=0), 'prices': {}}]
            meta = {'data_source': 'fixture', 'data_hash': 'fixture', 'strategy_version': 'fixture',
                    'execution_model': 'fixture', 'cost_model': 'fixture'}
            run_research(events, 10000, lambda day: True, lambda *args: 5, db_path=path, run_id=identifier,
                         metadata=meta, signals=[signal], risk_for_order=lambda *args: [])
            ledger = load_ledger(path, identifier, lambda day: True)
            with closing(sqlite3.connect(path)) as conn:
                metadata = json.loads(conn.execute('select metadata from ledger_runs_v5 where run_id=?',
                                                   (identifier,)).fetchone()[0])
            return audit_execution_evidence(ledger, metadata, lambda day: True), metadata

        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'audit.db'
            report, meta = run(path, 'empty_side', True)
            self.assertEqual(report['issues'], [])
            self.assertEqual(meta['observed_orders_v5']['buy']['displayed_shares'], 0)
            report, _ = run(path, 'missing_observation', False)
            self.assertEqual(report['orders_without_quote_evidence'], ['buy'])
