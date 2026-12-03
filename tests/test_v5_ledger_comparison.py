import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from core.ledger_comparison_v5 import compare_ledger_runs


class LedgerComparisonTests(unittest.TestCase):
    def test_positive_bootstrap_cannot_pass_without_saved_execution_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'old.db'
            start = datetime(2026, 1, 1, 15)
            end = start + timedelta(days=59)
            meta = {'data_source': 'fixture', 'data_hash': 'hash', 'execution_model': 'quote',
                    'cost_model': 'cost', 'strategy_version': 'fixture',
                    'oos_start': start.date().isoformat(), 'oos_end': end.date().isoformat()}
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('create table ledger_runs_v5(run_id text, metadata text)')
                conn.executemany('insert into ledger_runs_v5 values (?,?)',
                                 [('base', json.dumps(meta)), ('candidate', json.dumps(meta))])
            def trading(day):
                return True
            baseline, candidate = [SimpleNamespace(initial_cash=100, orders={}, closed_lots=[], _is_trading_day=trading,
                                   marks=[{'time': start+timedelta(days=i), 'equity': 100 * base ** (i+1)}
                                          for i in range(60)]) for base in (1, 1.01)]
            with patch('core.ledger_comparison_v5.load_ledger', side_effect=[candidate, baseline]):
                report = compare_ledger_runs(path, 'candidate', 'base', is_trading_day=trading,
                                             execution_verified=True, point_in_time_verified=True)
            self.assertGreater(report['comparison']['ci_low'], 0)
            self.assertEqual(report['version'], 1)
            self.assertEqual(report['oos_trading_days'], 60)
            self.assertGreater(report['candidate_daily_net_expectancy'], 0)
            self.assertTrue(report['execution_verified'])
            self.assertTrue(report['point_in_time_verified'])
            self.assertFalse(report['passed'])
            self.assertIn('候选账本：账本缺少委托行情观察记录', report['reasons'])

    def test_only_same_data_and_execution_assumptions_can_be_compared(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'research.db'
            meta = {'data_source': 'fixture', 'data_hash': 'hash', 'execution_model': 'quote',
                    'cost_model': 'cost', 'strategy_version': 'base'}
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('create table ledger_runs_v5(run_id text, metadata text)')
                conn.executemany('insert into ledger_runs_v5 values (?,?)',
                                 [('base', json.dumps(meta)), ('candidate', json.dumps({**meta, 'strategy_version': 'new'}))])
            start = datetime(2026, 1, 1, 15)
            ledger = SimpleNamespace(initial_cash=100, orders={}, closed_lots=[], _is_trading_day=lambda day: True,
                                     marks=[{'time': start+timedelta(days=i), 'equity': 100} for i in range(60)])
            with patch('core.ledger_comparison_v5.load_ledger', return_value=ledger):
                result = compare_ledger_runs(path, 'candidate', 'base', is_trading_day=lambda d: True,
                                             execution_verified=True, point_in_time_verified=True)
                self.assertFalse(result['passed'])
                self.assertEqual(result['candidate_metrics']['total_return'], 0)
                self.assertEqual(result['baseline_metrics']['trading_days'], 60)
            ledger.marks[0]['price_evidence'] = {'600000': {'price': 10, 'market_time': start, 'source': 'fixture'}}
            revised = SimpleNamespace(**vars(ledger))
            revised.marks = [{**ledger.marks[0], 'price_evidence': {
                '600000': {'price': 11, 'market_time': start, 'source': 'fixture'}}}, *ledger.marks[1:]]
            with patch('core.ledger_comparison_v5.load_ledger', side_effect=[ledger, revised]):
                with self.assertRaisesRegex(ValueError, '共同持仓 600000'):
                    compare_ledger_runs(path, 'candidate', 'base', is_trading_day=lambda d: True,
                                        execution_verified=True, point_in_time_verified=True)
            dividend_input = SimpleNamespace(**vars(ledger), cash_distributions=[
                {'code': '600000', 'record_date': start.date(), 'time': start + timedelta(days=1),
                 'available_at': start, 'source': 'fixture', 'net_per_share': 0.10}])
            with patch('core.ledger_comparison_v5.load_ledger', side_effect=[ledger, dividend_input]):
                with self.assertRaisesRegex(ValueError, '现金分派事件输入不一致'):
                    compare_ledger_runs(path, 'candidate', 'base', is_trading_day=lambda d: True,
                                        execution_verified=True, point_in_time_verified=True)
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('update ledger_runs_v5 set metadata=? where run_id=?',
                             (json.dumps({**meta, 'oos_start': '2026-01-01', 'oos_end': '2026-03-01'}), 'candidate'))
            with self.assertRaisesRegex(ValueError, 'oos_start'):
                compare_ledger_runs(path, 'candidate', 'base', is_trading_day=lambda d: True,
                                    execution_verified=True, point_in_time_verified=True)
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('update ledger_runs_v5 set metadata=? where run_id=?',
                             (json.dumps({**meta, 'strategy_version': 'new'}), 'candidate'))
            shifted = SimpleNamespace(initial_cash=100, orders={}, closed_lots=[], _is_trading_day=lambda day: True,
                                      marks=[{'time': row['time']+timedelta(days=1),
                                                               'equity': row['equity']} for row in ledger.marks])
            with patch('core.ledger_comparison_v5.load_ledger', side_effect=[ledger, shifted]):
                with self.assertRaises(ValueError):
                    compare_ledger_runs(path, 'candidate', 'base', is_trading_day=lambda d: True,
                                        execution_verified=True, point_in_time_verified=True)
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('update ledger_runs_v5 set metadata=? where run_id=?',
                             (json.dumps({**meta, 'cost_model': 'different'}), 'candidate'))
            with self.assertRaises(ValueError):
                compare_ledger_runs(path, 'candidate', 'base', is_trading_day=lambda d: True,
                                    execution_verified=True, point_in_time_verified=True)
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('update ledger_runs_v5 set metadata=? where run_id=?',
                             (json.dumps({**meta, 'cost_schedule_v5': {
                                 'version': 1, 'commission_rate': '0.0003',
                                 'minimum_commission': '5', 'transfer_rate': '0.00001',
                                 'stamp_rate': '0.0005'}}), 'candidate'))
            with self.assertRaisesRegex(ValueError, '冻结费用费率表'):
                compare_ledger_runs(path, 'candidate', 'base', is_trading_day=lambda d: True,
                                    execution_verified=True, point_in_time_verified=True)
