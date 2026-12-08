# -*- coding: utf-8 -*-
"""对照实验：如果「当日涨 5-7%、未触板」这个形态本身就值 +2%，那 hot 榜只是代理；
如果全宇宙同形态只有 0%，那 hot_stocks 表本身带前视（例如榜单是收盘后才生成/回填的）。
同时看 A1 子集次日收益里涨停占比，判断是否被「次日涨停」这一小撮撑起来。"""
import os, sqlite3
import pandas as pd
import numpy as np

ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
FDB = os.path.join(ROOT, 'data', 'cache', 'factor_daily.db')
KDB = os.path.join(ROOT, 'data', 'cache', 'kline_cache.db')

fc = sqlite3.connect('file:%s?mode=ro' % FDB.replace('\\','/'), uri=True)
hot = pd.read_sql_query('SELECT date, code FROM hot_stocks', fc); fc.close()
hot['date'] = hot['date'].astype(str); hot['code'] = hot['code'].astype(str).str.zfill(6)

kc = sqlite3.connect('file:%s?mode=ro' % KDB.replace('\\','/'), uri=True)
kl = pd.read_sql_query('SELECT code,date,high,low,close,volume,amount FROM kline_cache', kc); kc.close()
kl['date'] = kl['date'].astype(str)
kl = kl[(kl['close'] > 0) & (kl['high'] > 0) & (kl['volume'] > 0)].copy()
kl.sort_values(['code','date'], inplace=True)

kl['board'] = kl['code'].str[:3]
kl['lim'] = kl['board'].map(lambda b: 0.195 if b in ('300','301','688') else 0.095)
g = kl.groupby('code')['close']
kl['prev'] = g.shift(1)
kl['dret'] = kl['close'] / kl['prev'] - 1
kl['touched'] = kl['high'] >= kl['prev'] * (1 + kl['lim']) * 0.999
kl['r1'] = g.shift(-1) / kl['close'] - 1
kl['next_touch'] = kl.groupby('code')['touched'].shift(-1)

m = kl.merge(hot.assign(tagA=1)[['date','code','tagA']], on=['date','code'], how='left')
m['tagA'] = m['tagA'].fillna(0).astype(int)
m = m[m['prev'] > 0]

band = (m['dret'] > 0.05) & (m['dret'] <= 0.07) & (~m['touched'])
print('=== 形态对照：当日涨 5~7% 且全天未触板 ===')
for name, sub in (('在热榜 A1', m[band & (m['tagA']==1)]), ('不在榜', m[band & (m['tagA']==0)])):
    s = sub['r1'].dropna()
    print('%-10s n=%-6d r1 %+.4f%% 中位 %+.4f%% win %.1f%% | 次日涨停占比 %.1f%%' % (
        name, len(s), 100*s.mean(), 100*s.median(), 100*(s>0).mean(),
        100*sub['next_touch'].dropna().mean()))
print()
a1 = m[(m['tagA']==1) & (~m['touched'])]
print('A1 全体 n=%d  r1 %+.4f%% 中位 %+.4f%% win %.1f%%' % (
    len(a1['r1'].dropna()), 100*a1['r1'].dropna().mean(),
    100*a1['r1'].dropna().median(), 100*(a1['r1'].dropna()>0).mean()))
q = a1['r1'].dropna().quantile([0.05,0.25,0.5,0.75,0.95,0.99])
print('  r1 分位: ' + ' '.join('p%d %+.2f%%' % (int(k*100), 100*v) for k, v in q.items()))
print('  次日涨停占比 %.1f%% ；若剔除次日涨停，r1 = %+.4f%%' % (
    100*a1['next_touch'].dropna().mean(),
    100*a1.loc[~a1['next_touch'].fillna(False), 'r1'].dropna().mean()))
print()
print('=== 每日 A1 条数（判断榜单是不是收盘后才成形）===')
per = a1.groupby('date').size()
print('交易日 %d 天，A1 日均 %.2f 只，中位 %d，max %d，min %d' % (
    len(per), per.mean(), per.median(), per.max(), per.min()))
print('最近 10 天：' + ', '.join('%s:%d' % (d, n) for d, n in per.tail(10).items()))
