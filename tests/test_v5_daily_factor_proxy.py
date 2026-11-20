import unittest
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from scripts.audit_v5_daily_factor_proxy import build_decomp_panel, daily_proxy_panel


class DailyFactorProxyTests(unittest.TestCase):
    def test_audit_reads_committed_wal_and_leaves_source_sidecars_undisturbed(self):
        sessions = pd.bdate_range('2026-09-01', periods=25)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'cache.db'
            wal = path.with_name(path.name + '-wal')
            shm = path.with_name(path.name + '-shm')
            with closing(sqlite3.connect(path)) as conn:
                conn.execute('PRAGMA journal_mode=WAL')
                conn.execute('PRAGMA wal_autocheckpoint=0')
                conn.execute('CREATE TABLE kline_cache (code,date,open,close,volume)')
                conn.executemany('INSERT INTO kline_cache VALUES (?,?,?,?,?)',
                                 [('600000', at.date().isoformat(), 10, 11, 100) for at in sessions])
                conn.commit()
                source_before = [p.read_bytes() for p in (path, wal, shm)]
                with patch('scripts.audit_v5_daily_factor_proxy.cached_trading_days_readonly', return_value=sessions):
                    panel = build_decomp_panel(path, '2026-09-01', '2026-10-07')
                self.assertGreater(len(panel), 0)
                self.assertEqual([p.read_bytes() for p in (path, wal, shm)], source_before)
            self.assertFalse(wal.exists())
            self.assertFalse(shm.exists())
            with patch('scripts.audit_v5_daily_factor_proxy.cached_trading_days_readonly', return_value=sessions):
                self.assertEqual(len(build_decomp_panel(path, '2026-09-01', '2026-10-07')), len(panel))
            self.assertFalse(wal.exists())
            self.assertFalse(shm.exists())

    def test_sessions_cannot_jump_symbols_or_skip_a_no_trade_day(self):
        sessions = pd.bdate_range('2026-09-01', periods=25)
        rows = []
        for code, price in (('600000', 10), ('000001', 50)):
            missing = sessions[21] if code == '000001' else None
            for at in sessions:
                rows.append({'code': code, 'date': at, 'open': price, 'close': price + 1,
                             'volume': 0 if at == missing else 100})
        panel = daily_proxy_panel(pd.DataFrame(rows), sessions)
        a = panel.loc[panel['code'].eq('600000')].set_index('date')
        b = panel.loc[panel['code'].eq('000001')].set_index('date')
        self.assertTrue(pd.isna(a.loc[sessions[0], 'overnight_ret_d']))
        self.assertTrue(pd.isna(a.loc[sessions[19], 'total_20']))
        self.assertAlmostEqual(a.loc[sessions[20], 'total_20'], 0)
        self.assertAlmostEqual(a.loc[sessions[20], 'fwd_return'], 10)
        self.assertTrue(pd.isna(b.loc[sessions[20], 'fwd_return']))
        self.assertTrue(pd.isna(b.loc[sessions[22], 'overnight_ret_d']))
        self.assertTrue(pd.isna(b.loc[sessions[22], 'intraday_20']))
        self.assertTrue(pd.isna(b.loc[sessions[-1], 'fwd_return']))
