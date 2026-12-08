# -*- coding: utf-8 -*-
"""回归：实盘宽度闸门用当日 14:50 快照，不再把 T−1 当当日（2026-12-09）。"""
import os
import sqlite3
import tempfile
import unittest

import numpy as np
import pandas as pd

from core.market_gate import (MarketGate, compute_breadth,
                              compute_breadth_intraday)

AS_OF = '2026-12-08'


def _make_db(path, n_codes=300, extra_future=False, extra_old=False):
    dates = [d.strftime('%Y-%m-%d') for d in
             pd.bdate_range(end='2026-12-07', periods=20)]
    conn = sqlite3.connect(path)
    try:
        conn.execute('CREATE TABLE kline_cache (code TEXT, date TEXT, '
                     'open REAL, high REAL, low REAL, close REAL, '
                     'volume REAL, amount REAL)')
        rows = []
        for i in range(n_codes):
            code = '%06d' % i
            for d in dates:
                rows.append((code, d, 100.0, 100.0, 100.0, 100.0, 1.0, 100.0))
            if extra_future:
                rows.append((code, '2026-12-09', 1000.0, 1000.0, 1000.0,
                             1000.0, 1.0, 1000.0))
            if extra_old:
                rows.append((code, '2026-11-01', 9000.0, 9000.0, 9000.0,
                             9000.0, 1.0, 9000.0))
        conn.executemany('INSERT INTO kline_cache VALUES (?,?,?,?,?,?,?,?)', rows)
        conn.commit()
    finally:
        conn.close()
    return dates


def _quotes(n=300, above=None):
    codes = ['%06d' % i for i in range(n)]
    if above is None:
        above = int(n * 0.6)
    prices = [110.0] * above + [90.0] * (n - above)
    return pd.DataFrame({'code': codes, 'price': prices})


class IntradayBreadthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = os.path.join(self.tmp.name, 'kline_cache.db')

    def tearDown(self):
        self.tmp.cleanup()

    def test_snapshot_price_replaces_close_and_direction_matches(self):
        _make_db(self.db)
        q = _quotes()
        got = compute_breadth_intraday(q, AS_OF, db_path=self.db)
        self.assertIsNotNone(got)
        self.assertEqual(got['date'], AS_OF)
        self.assertEqual(got['n_valid'], 300)
        self.assertAlmostEqual(got['breadth'], 0.6, places=8)
        gate = MarketGate({'min_codes': 200}, db_path=self.db)
        res = gate.evaluate(AS_OF, quotes=q)
        self.assertTrue(res['open'])
        self.assertAlmostEqual(res['breadth'], 0.6, places=8)
        self.assertEqual(res['top_n'], 2)

    def test_directional_flip_closes_gate(self):
        _make_db(self.db)
        q = _quotes(above=100)
        gate = MarketGate({'min_codes': 200}, db_path=self.db)
        res = gate.evaluate(AS_OF, quotes=q)
        self.assertFalse(res['open'])
        self.assertAlmostEqual(res['breadth'], 100.0 / 300.0, places=8)

    def test_t1_breadth_would_have_been_wrong(self):
        _make_db(self.db)
        # T−1 全票 close=100 -> MA20=100 -> 没有票严格站上（breadth=0）。
        old = compute_breadth(AS_OF, db_path=self.db)
        self.assertIsNotNone(old)
        self.assertAlmostEqual(old['breadth'], 0.0, places=8)
        new = compute_breadth_intraday(_quotes(), AS_OF, db_path=self.db)
        self.assertAlmostEqual(new['breadth'], 0.6, places=8)

    def test_future_and_20th_old_bar_excluded(self):
        _make_db(self.db, extra_future=True, extra_old=True)
        got = compute_breadth_intraday(_quotes(), AS_OF, db_path=self.db)
        self.assertAlmostEqual(got['breadth'], 0.6, places=8)

    def test_min_codes_fail_open(self):
        _make_db(self.db, n_codes=100)
        gate = MarketGate({'min_codes': 200}, db_path=self.db)
        res = gate.evaluate(AS_OF, quotes=_quotes(n=100))
        self.assertTrue(res['open'])
        self.assertIsNone(res['breadth'])

    def test_missing_columns_and_missing_history_fail_open(self):
        _make_db(self.db)
        gate = MarketGate({'min_codes': 200}, db_path=self.db)
        bad = gate.evaluate(AS_OF, quotes=pd.DataFrame({'code': ['000001']}))
        self.assertTrue(bad['open'])
        self.assertIsNone(bad['breadth'])
        short = pd.DataFrame({'code': ['999999'], 'price': [110.0]})
        got = gate.evaluate(AS_OF, quotes=short)
        self.assertTrue(got['open'])
        self.assertIsNone(got['breadth'])

    def test_code_normalization_and_duplicate_codes(self):
        _make_db(self.db)
        q = pd.DataFrame({'code': ['0', '1', '000001'], 'price': [110.0, 110.0, 90.0]})
        got = compute_breadth_intraday(q, AS_OF, db_path=self.db, min_codes=2)
        self.assertIsNotNone(got)
        self.assertEqual(got['n_codes'], 2)
        self.assertEqual(got['n_valid'], 2)

    def test_backtest_path_unchanged(self):
        _make_db(self.db)
        gate = MarketGate({'min_codes': 200}, db_path=self.db)
        gate._series = pd.DataFrame(
            {'breadth': [0.1], 'n_valid': [300], 'n_codes': [300]},
            index=pd.Index([AS_OF], name='date'))
        hist = gate.evaluate(AS_OF)
        self.assertFalse(hist['open'])
        self.assertAlmostEqual(hist['breadth'], 0.1, places=8)
        live = gate.evaluate(AS_OF, quotes=_quotes())
        self.assertTrue(live['open'])
        self.assertAlmostEqual(live['breadth'], 0.6, places=8)


class RealReplayTests(unittest.TestCase):
    def test_1208_close_proxy_matches_close_based_breadth(self):
        db = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          'data', 'cache', 'kline_cache.db')
        if not os.path.exists(db):
            self.skipTest('生产 kline_cache.db 不存在')
        conn = sqlite3.connect('file:' + db.replace(os.sep, '/') + '?mode=ro', uri=True)
        try:
            latest = conn.execute('SELECT MAX(date) FROM kline_cache').fetchone()[0]
            if latest != AS_OF:
                self.skipTest('缓存最新交易日已不是 2026-12-08，跳过实盘回放')
            rows = conn.execute(
                'SELECT code, close FROM kline_cache WHERE date = ? '
                'AND close > 0 ORDER BY code', (AS_OF,)).fetchall()
        finally:
            conn.close()
        if len(rows) < 200:
            self.skipTest('当日有效票不足')
        q = pd.DataFrame(rows, columns=['code', 'price'])
        intraday = compute_breadth_intraday(q, AS_OF, db_path=db, min_codes=200)
        historic = compute_breadth(AS_OF, db_path=db, min_codes=200)
        self.assertIsNotNone(intraday)
        self.assertIsNotNone(historic)
        # 当日 14:50 代理价与收盘价有几个基点差，导致约 0.0008 的宽度差；
        # 两个口径都 > 0.40，闸门结论一致（这才是实盘关心的）。
        self.assertAlmostEqual(intraday['breadth'], historic['breadth'], delta=0.005)
        self.assertGreater(intraday['breadth'], 0.40)
        self.assertTrue(MarketGate({}, db_path=db).evaluate(AS_OF, quotes=q)['open'])


if __name__ == '__main__':
    unittest.main()
