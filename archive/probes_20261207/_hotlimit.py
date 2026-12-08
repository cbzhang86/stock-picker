# -*- coding: utf-8 -*-
"""hot 票在当日 14:46 到底买不买得到：用「收盘即涨停」与「当日最高触及涨停」两个代理。"""
import os, sqlite3
import pandas as pd

ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
FDB = os.path.join(ROOT, 'data', 'cache', 'factor_daily.db')
KDB = os.path.join(ROOT, 'data', 'cache', 'kline_cache.db')

fc = sqlite3.connect('file:%s?mode=ro' % FDB.replace('\\','/'), uri=True)
hot = pd.read_sql_query('SELECT date, code FROM hot_stocks', fc); fc.close()
hot['date'] = hot['date'].astype(str); hot['code'] = hot['code'].astype(str).str.zfill(6)

kc = sqlite3.connect('file:%s?mode=ro' % KDB.replace('\\','/'), uri=True)
kl = pd.read_sql_query('SELECT code, date, open, high, low, close FROM kline_cache', kc); kc.close()
kl['date'] = kl['date'].astype(str)
kl = kl[(kl['close'] > 0) & (kl['high'] > 0)].copy()
kl.sort_values(['code','date'], inplace=True)
kl['prev'] = kl.groupby('code')['close'].shift(1)
kl['up_lim'] = kl['prev'] * 1.095
kl['hit_limit'] = kl['high'] >= kl['up_lim']
kl['close_limit'] = kl['close'] >= kl['up_lim']
kl['dret'] = kl['close'] / kl['prev'] - 1

m = hot.merge(kl[['code','date','dret','hit_limit','close_limit']], on=['code','date'], how='inner')
n = len(m)
print('hot 与日线相交 %d 行' % n)
print('收盘即涨停        : %d 行 (%.2f%%)' % (m['close_limit'].sum(), 100.0*m['close_limit'].mean()))
print('当日最高触及涨停  : %d 行 (%.2f%%)' % (m['hit_limit'].sum(), 100.0*m['hit_limit'].mean()))
print('全天未触板        : %d 行 (%.2f%%)' % ((~m['hit_limit']).sum(), 100.0*(~m['hit_limit']).mean()))
sub = m[~m['hit_limit']]
print('未触板票的当日涨幅均值 %.3f%%' % (100*sub['dret'].mean()))
print('分年 未触板占比：')
for y in ('2024','2025','2026'):
    s = m[m['date'].str.startswith(y)]
    print('  %s: %d 行，未触板 %.2f%%' % (y, len(s), 100.0*(~s['hit_limit']).mean()))
