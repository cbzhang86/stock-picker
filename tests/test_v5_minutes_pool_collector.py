"""候选池 5 分钟线采集的行为契约（scripts/collect_v5_minutes_pool.py）。

只锁口径，不测网络：所有请求都用注入的假 get 打桩。
"""
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from unittest.mock import MagicMock

from scripts import collect_v5_minutes_pool as collector


def payload(rows):
    response = MagicMock()
    response.text = __import__('json').dumps(rows)
    response.raise_for_status = MagicMock()
    return response


def bar(at, close='10.0', volume='100', amount='1000'):
    return {'day': at, 'open': '9.8', 'high': '10.2', 'low': '9.7',
            'close': close, 'volume': volume, 'amount': amount}


class SymbolTests(unittest.TestCase):
    def test_symbol_prefixes_follow_the_market(self):
        self.assertEqual(collector._symbol('600519'), 'sh600519')
        self.assertEqual(collector._symbol('689009'), 'sh689009')
        self.assertEqual(collector._symbol('000001'), 'sz000001')
        self.assertEqual(collector._symbol('302132'), 'sz302132')

    def test_symbol_rejects_bad_codes(self):
        for code in ('60051', '60051a', '', '920001', '400001'):
            with self.subTest(code=code), self.assertRaises(ValueError):
                collector._symbol(code)


class BuildFrameTests(unittest.TestCase):
    def test_unfinished_bar_is_dropped(self):
        # 新浪把 bar 标在区间右端点：10:23 请求会带回 10:30:00 的未完成 bar，
        # 直接入库会违反「只能写下载时刻之前已结束记录」的库契约。
        rows = [bar('2026-12-08 10:20:00'), bar('2026-12-08 10:25:00'), bar('2026-12-08 10:30:00')]
        frame = collector.build_frame(rows, datetime(2026, 12, 8, 10, 27))
        self.assertEqual([str(t) for t in frame['market_time']],
                         ['2026-12-08 10:20:00', '2026-12-08 10:25:00'])

    def test_missing_field_is_rejected(self):
        rows = [{'day': '2026-12-08 10:20:00', 'open': '1', 'high': '1', 'low': '1',
                 'close': '1', 'volume': '1'}]
        with self.assertRaises(ValueError):
            collector.build_frame(rows, datetime(2026, 12, 8, 10, 30))

    def test_numeric_fields_are_coerced_and_sorted(self):
        rows = [bar('2026-12-08 10:25:00'), bar('2026-12-08 10:20:00')]
        frame = collector.build_frame(rows, datetime(2026, 12, 8, 10, 30))
        self.assertEqual(list(frame['close']), [10.0, 10.0])
        self.assertTrue(frame['market_time'].is_monotonic_increasing)


class CollectTests(unittest.TestCase):
    def test_failures_are_counted_not_raised(self):
        calls = {'n': 0}

        def get(url, params=None, headers=None, timeout=None):
            calls['n'] += 1
            if params['symbol'] == 'sz000001':
                raise RuntimeError('network down')
            return payload([bar('2026-12-08 10:20:00')])

        appended = []
        with unittest.mock.patch('core.pit_minute_store_v5.append_minutes',
                                 side_effect=lambda *a, **k: appended.append((a[1], k['source']))):
            stats = collector.collect(['600519', '000001'], db_path='ignored',
                                      retrieved_at=datetime(2026, 12, 8, 10, 30),
                                      workers=1, retries=0, get=get)
        self.assertEqual(stats['stored'], 1)
        self.assertEqual(stats['failed'], 1)
        self.assertEqual(stats['bars'], 1)
        self.assertEqual(appended, [('600519', 'sina_minute_5m')])
        # 失败的那只重试 0 次 → 只请求一次；成功的一只请求一次。
        self.assertEqual(calls['n'], 2)

    def test_all_empty_returns_nonzero_exit(self):
        # 必须给非空的 --codes 让 split 出来是空表；传空串会落进 --scope pool
        # 分支去读真库并真的发起网络采集（本用例曾经因此挂住）。
        self.assertEqual(collector.main(['--codes', ',,']), 1)


if __name__ == '__main__':
    unittest.main()
