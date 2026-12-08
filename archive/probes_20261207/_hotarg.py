# -*- coding: utf-8 -*-
"""重跑 hot_theme 事件研究，为「归零是否激进」提供可复现证据。"""
import os, sqlite3, sys
import pandas as pd

ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
sys.path.insert(0, ROOT)
FDB = os.path.join(ROOT, 'data', 'cache', 'factor_daily.db')
KDB = os.path.join(ROOT, 'data', 'cache', 'kline_cache.db')

fc = sqlite3.connect('file:%s?mode=ro' % FDB.replace('\\', '/'), uri=True)
hot = pd.read_sql_query('SELECT date, code FROM hot_stocks', fc)
fc.close()
print('hot_stocks 行数 %d / 交易日 %d / 股票 %d / 范围 %s~%s'
      % (len(hot), hot['date'].nunique(), hot['code'].nunique(),
         hot['date'].min(), hot['date'].max()))

kc = sqlite3.connect('file:%s?mode=ro' % KDB.replace('\\', '/'), uri=True)
kl = pd.read_sql_query('SELECT code, date, open, close, volume FROM kline_cache', kc)
kc.close()
kl = kl[kl['close'] > 0].copy()
kl['date'] = kl['date'].astype(str)
kl.sort_values(['code', 'date'], inplace=True)
kl['fwd1'] = kl.groupby('code')['close'].shift(-1) / kl['close'] - 1
kl['fwd3'] = kl.groupby('code')['close'].shift(-3) / kl['close'] - 1
kl['fwd5'] = kl.groupby('code')['close'].shift(-5) / kl['close'] - 1
kl['nopen'] = kl.groupby('code')['open'].shift(-1)
kl['fwd1o'] = kl['nopen'] / kl['close'] - 1
kl['fwd3o'] = kl.groupby('code')['close'].shift(-3) / kl['close'] - 1
kl['dret'] = kl.groupby('code')['close'].pct_change()

hot['date'] = hot['date'].astype(str)
hot['code'] = hot['code'].astype(str).str.zfill(6)
m = hot.merge(kl[['code','date','dret','fwd1','fwd3','fwd5','fwd1o','nopen']], on=['code','date'], how='inner')
print('与日线相交 %d 行' % len(m))
lim = m[m['dret'] >= 0.095]
print('当日已涨停占比 %.2f%%（%d 行）；hot 当日均涨 %.4f%% vs 全宇宙 %.4f%%'
      % (100.0*len(lim)/len(m), len(lim), 100*m['dret'].mean(),
         100*kl['dret'].mean()))

execu = m[(m['dret'] < 0.095) & (m['nopen'] > 0)]
print('可执行口径（当日未涨停+次日有量）%d 行 = %.2f%%' % (len(execu), 100.0*len(execu)/len(m)))

def stat(df, col):
    s = df[col].dropna()
    return 'n=%d 均值%+.4f%% 胜率%.2f%%' % (len(s), 100*s.mean(), 100*(s>0).mean())

print('--- 从 D+1 开盘买入')
print('HOT  n1 ' + stat(execu, 'fwd1o'))
print('HOT  n3 ' + stat(execu, 'fwd3o'))
print('HOT  n5 ' + stat(execu, 'fwd5'))
u = kl[(kl['nopen'] > 0)]
print('UNIV n1 ' + stat(u, 'fwd1o'))
print('UNIV n3 ' + stat(u, 'fwd3o'))
print('UNIV n5 ' + stat(u, 'fwd5'))

print('--- 分年 n1（D+1 开盘买入）')
for y in ('2024', '2025', '2026'):
    h = execu[execu['date'].str.startswith(y)]['fwd1o'].dropna()
    a = u[u['date'].str.startswith(y)]['fwd1o'].dropna()
    if len(h) and len(a):
        print('%s HOT %+.4f%% (n=%d) vs UNIV %+.4f%% (n=%d) edge %+.4fpp'
              % (y, 100*h.mean(), len(h), 100*a.mean(), len(a), 100*(h.mean()-a.mean())))
