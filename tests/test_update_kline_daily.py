# -*- coding: utf-8 -*-
"""scripts/update_kline_daily.py 的离线单元测试（全部打桩取数，不联网）。

2026-12-05：中途加过「当天拿到 200 只就停」的加速开关，当天就撤掉了。
理由见 scripts/update_kline_daily.py 的模块 docstring——池内 amt20 分位要求每只票
都有 20 日均额，只补 200 只等于让 96% 的票停在昨日，缓存最后一天就成了 200 只
的截面。现在默认拉完全市场（实测 5224 只 / 93.3 秒 / 0 失败），截断只能显式
传 --stop-codes，测试覆盖「默认全拉」与「显式截断」两条路径。
"""

import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'scripts'))

import update_kline_daily as upd  # noqa: E402

SEED_DAY = '2026-12-03'
TARGET_DAY = '2026-12-04'


def make_db(path):
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            'CREATE TABLE kline_cache (code TEXT, date TEXT, open REAL, high REAL, '
            'low REAL, close REAL, volume REAL, amount REAL, PRIMARY KEY (code, date))')
        conn.executemany(
            'INSERT INTO kline_cache VALUES (?,?,?,?,?,?,?,?)',
            [('600000', SEED_DAY, 10.0, 10.5, 9.9, 10.2, 1e6, 1e7),
             ('000001', SEED_DAY, 12.0, 12.5, 11.9, 12.2, 2e6, 2e7)])
        conn.commit()
    finally:
        conn.close()
    return path


def fake_fetch(bar_day=TARGET_DAY, calls=None):
    """模拟新浪：每只票返回一根 bar（7 字段）。"""
    def _one(symbol, datalen=8):
        code = symbol[2:]
        if calls is not None:
            calls.append(code)
        return [[bar_day, 10.0, 10.5, 9.9, 10.2, 1e6, 1e7]]
    return _one


class TestSinaSymbol(unittest.TestCase):

    def test_prefix(self):
        self.assertEqual(upd.sina_symbol('600000'), 'sh600000')
        self.assertEqual(upd.sina_symbol('000001'), 'sz000001')
        self.assertEqual(upd.sina_symbol('900901'), 'sh900901')  # 沪 B 走 sh

    def test_out_of_scope_codes_are_rejected_not_mislabelled(self):
        # 2026-12-08：此前「非 6/9 一律 sz」，920xxx（北交所）被拼成 sh920xxx、
        # 200xxx（深 B）被拼成 sz200xxx，两边都只拿回空数组 —— 空数组既不计
        # failures 也凑不满 min_codes，最后被误读成「这只票今天没数据」。
        for code in ('920001', '200001', '430001'):
            with self.subTest(code=code), self.assertRaises(ValueError):
                upd.sina_symbol(code)


class TestCoverageStop(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db = make_db(os.path.join(self.tmpdir, 'k.db'))
        self.codes = ['%06d' % (600000 + i) for i in range(500)]

    def tearDown(self):
        try:
            os.remove(self.db)
        except OSError:
            pass

    def test_default_pulls_whole_market(self):
        """默认不截断：5224 只就是 5224 只，否则缓存最后一天只有部分票。"""
        calls = []
        receipt = upd.update(date(2026, 12, 4), path=self.db, source='sina',
                             fetch_codes=lambda: list(self.codes),
                             fetch_one=fake_fetch(calls=calls), workers=8)
        self.assertTrue(receipt['success'], receipt['reason'])
        self.assertIsNone(upd.COVERAGE_STOP_CODES)
        self.assertEqual(len(calls), len(self.codes))
        self.assertEqual(receipt['written'], len(self.codes))

    def test_stop_codes_must_be_opted_in(self):
        """显式传 stop_codes 才截断（离线调试用），且不拉完全市场。"""
        calls = []
        receipt = upd.update(date(2026, 12, 4), path=self.db, source='sina',
                             fetch_codes=lambda: list(self.codes),
                             fetch_one=fake_fetch(calls=calls), workers=8,
                             min_codes=200, stop_codes=200)
        self.assertTrue(receipt['success'], receipt['reason'])
        self.assertGreaterEqual(receipt['written'], 200)
        # 允许在飞任务带来的少量超出，但不能把 500 只全拉一遍
        self.assertLess(len(calls), len(self.codes))

    def test_coverage_below_threshold_fails(self):
        receipt = upd.update(date(2026, 12, 4), path=self.db, source='sina',
                             fetch_codes=lambda: ['600001', '600002'],
                             fetch_one=fake_fetch(), workers=2, min_codes=200)
        self.assertFalse(receipt['success'])
        self.assertIn('新浪日线覆盖不足', receipt['reason'])

    def _seed_target_for_all(self):
        """把库里已有的每只票都补上 TARGET_DAY 一行（= 真的已经补过）。"""
        codes = upd._cache_codes(self.db)
        conn = sqlite3.connect(self.db)
        try:
            conn.executemany(
                'INSERT OR REPLACE INTO kline_cache VALUES (?,?,?,?,?,?,?,?)',
                [(code, TARGET_DAY, 1.0, 1.0, 1.0, 1.0, 1e5, 1e5) for code in codes])
            conn.commit()
        finally:
            conn.close()
        return codes

    def test_already_current_skips_fetch(self):
        self._seed_target_for_all()
        calls = []
        receipt = upd.update(date(2026, 12, 4), path=self.db, source='sina',
                             fetch_codes=lambda: list(self.codes),
                             fetch_one=fake_fetch(calls=calls), min_codes=200)
        self.assertTrue(receipt['success'])
        self.assertEqual(receipt['reason'], 'already_current')
        self.assertEqual(calls, [])

    def test_partial_target_day_triggers_full_refetch(self):
        """今天只有几只票有行 ≠ 今天已经补过（2026-12-06 的陷阱）。

        14:50 的 eod 链路会顺带把当日盘中的 K 线写进缓存（几十只），MAX(date)
        于是等于今天；只按 MAX(date) 判就跳过了补齐，池内 amt20 分位将在几十只
        的截面上算出来。覆盖率不足必须重拉全市场。
        """
        conn = sqlite3.connect(self.db)
        try:
            conn.execute('INSERT INTO kline_cache VALUES (?,?,?,?,?,?,?,?)',
                         ('600009', TARGET_DAY, 1.0, 1.0, 1.0, 1.0, 1e5, 1e5))
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(upd.last_cached_date(self.db), TARGET_DAY)
        calls = []
        receipt = upd.update(date(2026, 12, 4), path=self.db, source='sina',
                             fetch_codes=lambda: list(self.codes),
                             fetch_one=fake_fetch(calls=calls), workers=8,
                             min_codes=200)
        self.assertTrue(receipt['success'], receipt['reason'])
        self.assertNotEqual(receipt['reason'], 'already_current')
        self.assertGreater(len(calls), 0)
        self.assertGreaterEqual(receipt['covered_codes'], int(len(self.codes) * 0.98))


if __name__ == '__main__':
    unittest.main()
