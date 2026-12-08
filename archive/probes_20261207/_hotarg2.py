# -*- coding: utf-8 -*-
"""hot_theme 事件研究：从 D+1 开盘买入，持有到 D+n 收盘（真实可执行口径）。"""
import os, sqlite3, sys
import pandas as pd

ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
FDB = os.path.join(ROOT, 'data', 'cache', 'factor_daily.db')
KDB = os.path.join(ROOT, 'data', 'cache', 'kline_cache.db')

fc = sqlite3.connect('file:%s?mode=ro' % FDB.replace('\\', '/'), uri=True)
hot = pd.read_sql_query('SELECT date, code FROM hot_stocks', fc)
fc.close()
hot['date'] = hot['date'].astype(str)
hot['code'] = hot['code'].astype(str).str.zfill(6)

kc = sqlite3.connect('file:%s?mode=ro' % KDB.replace('\\', '/'), uri=True)
kl = pd.read_sql_query('SELECT code, date, open, close FROM kline_cache', kc)
kc.close()
kl['date'] = kl['date'].astype(str)
kl = kl[(kl['close'] > 0) & (kl['open'] > 0)].copy()
kl.sort_values(['code', 'date'], inplace=True)
g = kl.groupby('code')
kl['dret'] = g['close'].pct_change()
kl['open1'] = g['open'].shift(-1)
kl['close1'] = g['close'].shift(-1)
kl['close3'] = g['close'].shift(-3)
kl['close5'] = g['close'].shift(-5)
for n, c in (('1', 'close1'), ('3', 'close3'), ('5', 'close5')):
    kl['oc' + n] = kl[c] / kl['open1'] - 1
kl['gap'] = kl['open1'] / kl['close'] - 1

m = hot.merge(kl[['code','date','dret','open1','gap','oc1','oc3','oc5']], on=['code','date'], how='inner')
execu = m[(m['dret'] < 0.095) & (m['open1'] > 0)]

def stat(df, col):
    s = df[col].dropna()
    if not len(s):
        return 'n=0'
    return 'n=%d 均值%+.4f%% 中位%+.4f%% 胜率%.2f%%' % (len(s), 100*s.mean(), 100*s.median(), 100*(s>0).mean())

u = kl[(kl['open1'] > 0)]
print('HOT 可执行 %d 行 (%.2f%%)' % (len(execu), 100.0*len(execu)/len(m)))
print('--- 隔夜跳空 close(T)->open(T+1)')
print('HOT  ' + stat(execu, 'gap'))
print('UNIV ' + stat(u, 'gap'))
print('--- 从 D+1 开盘买入，持有到 D+n 收盘')
for col, name in (('oc1','持有1日'), ('oc3','持有3日'), ('oc5','持有5日')):
    print('%s HOT  %s' % (name, stat(execu, col)))
    print('%s UNIV %s' % (name, stat(u, col)))
print('--- 分年 持有1日')
for y in ('2024', '2025', '2026'):
    h = execu[execu['date'].str.startswith(y)]['oc1'].dropna()
    a = u[u['date'].str.startswith(y)]['oc1'].dropna()
    if len(h) and len(a):
        print('%s HOT %+.4f%% (n=%d) vs UNIV %+.4f%% (n=%d) edge %+.4fpp'
              % (y, 100*h.mean(), len(h), 100*a.mean(), len(a), 100*(h.mean()-a.mean())))
print('--- 分年 持有5日')
for y in ('2024', '2025', '2026'):
    h = execu[execu['date'].str.startswith(y)]['oc5'].dropna()
    a = u[u['date'].str.startswith(y)]['oc5'].dropna()
    if len(h) and len(a):
        print('%s HOT %+.4f%% vs UNIV %+.4f%% edge %+.4fpp'
              % (y, 100*h.mean(), 100*a.mean(), 100*(h.mean()-a.mean())))
