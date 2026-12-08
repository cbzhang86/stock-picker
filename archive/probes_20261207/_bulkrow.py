import os, sys, json
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, ROOT); os.chdir(ROOT)
import baostock as bs
from core.baostock_rows import read_complete_rows
from scripts.prewarm_v5_kline import BAOSTOCK_FIELDS
bs.login()
try:
    r = bs.query_daily_history_k_AStock(date='2026-12-07')
    rows = read_complete_rows(r)
    print('total rows', len(rows))
    bad = 0; bad_list = []
    for raw in rows:
        d = dict(zip(BAOSTOCK_FIELDS, raw))
        try:
            float(d['open']); float(d['high']); float(d['low']); float(d['close']);
            float(d['volume']); float(d['amount']); float(d['preclose'])
        except (TypeError, ValueError):
            bad += 1; bad_list.append((d['code'], d['date'], d['open'], d['close'], repr(d['volume']), repr(d['amount']), d['preclose'], d['tradestatus'], d['adjustflag']))
    print('bad rows', bad)
    for row in bad_list[:15]: print(row)
finally:
    bs.logout()
