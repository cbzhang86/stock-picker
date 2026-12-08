# -*- coding: utf-8 -*-
"""我们真实的买入口径是 T 日尾盘（14:53-14:57），所以要看「T 收盘买入、持有 N 天」。
同时必须区分「当天收盘封涨停（买不到）」与「没封板（买得到）」。"""
import os, sqlite3
import pandas as pd
import numpy as np

ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
FDB = os.path.join(ROOT, 'data', 'cache', 'factor_daily.db')
KDB = os.path.join(ROOT, 'data', 'cache', 'kline_cache.db')

fc = sqlite3.connect('file:%s?mode=ro' % FDB.replace('\\','/'), uri=True)
hot = pd.read_sql_query('SELECT date, code FROM hot_stocks', fc); fc.close()
hot['date'] = hot['date'].astype(str); hot['code'] = hot['code'].astype(str).str.zfill(6)
hot['is_hot'] = 1

kc = sqlite3.connect('file:%s?mode=ro' % KDB.replace('\\','/'), uri=True)
kl = pd.read_sql_query('SELECT code,date,open,high,low,close FROM kline_cache', kc); kc.close()
kl['date'] = kl['date'].astype(str)
kl = kl[(kl['close'] > 0) & (kl['high'] > 0)].copy()
kl.sort_values(['code','date'], inplace=True)
g = kl.groupby('code')['close']
kl['prev'] = g.shift(1)
kl['up_lim'] = kl['prev'] * 1.095
kl['sealed'] = kl['close'] >= kl['up_lim']   # 收盘封板 = 14:5x 买不进
for n in (1,3,5):
    kl['c%d' % n] = g.shift(-n)
    kl['r%d' % n] = kl['c%d' % n] / kl['close'] - 1

m = kl.merge(hot[['date','code','is_hot']], on=['code','date'], how='left')
m['is_hot'] = m['is_hot'].fillna(0).astype(int)
m = m[m['prev'] > 0]

def stat(sub, label):
    out = [label]
    for n in (1,3,5):
        s = sub['r%d' % n].dropna()
        if len(s) < 50:
            out.append('n%d n=%d 样本不足' % (n, len(s))); continue
        out.append('n%d %+.4f%% (win %.2f%%, n=%d)' % (n, 100*s.mean(), 100*(s>0).mean(), len(s)))
    return ' | '.join(out)

print('=== 口径：T 日收盘买入（= 我们 14:53-14:57 实盘），持有到 T+n 收盘 ===')
hot_all = m[m['is_hot'] == 1]
print(stat(hot_all, 'HOT 全部热榜票        '))
print(stat(hot_all[~hot_all['sealed']], 'HOT 当日未封板(买得到)'))
print(stat(m[m['is_hot'] == 0], 'UNIVERSE 非热榜票      '))
print()
print('=== 分年（HOT 未封板 vs UNIVERSE）===')
for y in ('2024','2025','2026'):
    hh = hot_all[(hot_all['date'].str.startswith(y)) & (~hot_all['sealed'])]
    uu = m[(m['is_hot'] == 0) & (m['date'].str.startswith(y))]
    print(y, stat(hh, '  HOT'), '||', stat(uu, 'UNI'))
