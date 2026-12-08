# -*- coding: utf-8 -*-
"""决定性检验：0.55 权重的 hot_theme 在真实回测里到底选出了几只热榜票？"""
import os, sqlite3, sys
import pandas as pd

ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
BT = os.path.join(ROOT, 'data', 'cache', 'backtest_cache.db')
FDB = os.path.join(ROOT, 'data', 'cache', 'factor_daily.db')

c = sqlite3.connect('file:%s?mode=ro' % BT.replace('\\','/'), uri=True)
tr = pd.read_sql_query('SELECT run_id, date, code, name, score, buy_price, return_t1 FROM backtest_trades', c)
c.close()
print('backtest_trades 总 %d 笔，run 分布：' % len(tr))
print(tr.groupby('run_id').size().to_string())

fc = sqlite3.connect('file:%s?mode=ro' % FDB.replace('\\','/'), uri=True)
hot = pd.read_sql_query('SELECT date, code FROM hot_stocks', fc)
fc.close()
hot['date'] = hot['date'].astype(str); hot['code'] = hot['code'].astype(str).str.zfill(6)
hs = set(zip(hot['date'], hot['code']))

for rid, sub in tr.groupby('run_id'):
    sub = sub.copy()
    sub['code'] = sub['code'].astype(str).str.zfill(6)
    sub['date'] = sub['date'].astype(str)
    inhot = sum(1 for d, k in zip(sub['date'], sub['code']) if (d, k) in hs)
    print('run %s: %d 笔，其中当日热榜票 %d 笔 (%.1f%%)'
          % (rid, len(sub), inhot, 100.0*inhot/len(sub) if len(sub) else 0))
