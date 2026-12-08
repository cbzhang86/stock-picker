# -*- coding: utf-8 -*-
"""上一版用统一 9.5% 判定涨停，把创业板/科创板（20% 涨停）的 10% 涨幅票误判成「封板」，
导致「未封板」子集被系统性偏向创业板。这里按板块给不同涨停阈值重算。"""
import os, sqlite3
import pandas as pd

ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
FDB = os.path.join(ROOT, 'data', 'cache', 'factor_daily.db')
KDB = os.path.join(ROOT, 'data', 'cache', 'kline_cache.db')

fc = sqlite3.connect('file:%s?mode=ro' % FDB.replace('\\','/'), uri=True)
hot = pd.read_sql_query('SELECT date, code FROM hot_stocks', fc); fc.close()
hot['date'] = hot['date'].astype(str); hot['code'] = hot['code'].astype(str).str.zfill(6)

kc = sqlite3.connect('file:%s?mode=ro' % KDB.replace('\\','/'), uri=True)
kl = pd.read_sql_query('SELECT code,date,open,high,low,close FROM kline_cache', kc); kc.close()
kl['date'] = kl['date'].astype(str)
kl = kl[(kl['close'] > 0) & (kl['high'] > 0)].copy()
kl.sort_values(['code','date'], inplace=True)

kl['board'] = kl['code'].str[:3]
kl['lim'] = kl['board'].map(lambda b: 0.195 if b in ('300','301','688') else 0.095)
g = kl.groupby('code')['close']
kl['prev'] = g.shift(1)
kl['dret'] = kl['close'] / kl['prev'] - 1
kl['up_lim'] = kl['prev'] * (1 + kl['lim'])
kl['sealed'] = kl['close'] >= kl['up_lim'] * 0.999
kl['touched'] = kl['high'] >= kl['up_lim'] * 0.999
for n in (1, 3, 5):
    kl['r%d' % n] = g.shift(-n) / kl['close'] - 1

m = kl.merge(hot.assign(tagA=1)[['date','code','tagA']], on=['date','code'], how='left')
m['tagA'] = m['tagA'].fillna(0).astype(int)
m = m[m['prev'] > 0]

def stat(sub, label):
    parts = [label]
    for n in (1, 3, 5):
        s = sub['r%d' % n].dropna()
        if len(s) < 50:
            parts.append('n%d 样本%d不足' % (n, len(s))); continue
        parts.append('n%d %+.4f%% (win %.1f%%, n=%d)' % (n, 100*s.mean(), 100*(s>0).mean(), len(s)))
    return ' | '.join(parts)

a = m[m['tagA'] == 1]
print('热榜票 %d 行；按板块涨停阈值重算后：' % len(a))
print('  收盘封板 %.2f%%   全天曾触板 %.2f%%   全天未触板 %.2f%% (n=%d)' % (
    100*a['sealed'].mean(), 100*a['touched'].mean(), 100*(~a['touched']).mean(), (~a['touched']).sum()))
print('  当日涨幅 mean %+.2f%% median %+.2f%%' % (100*a['dret'].mean(), 100*a['dret'].median()))
print()
print('买入口径：T 日收盘买入（14:53-14:57 实盘），持有到 T+n 收盘')
print(stat(a, 'A  当日榜 全部        '))
print(stat(a[~a['touched']], 'A1 当日榜 全天未触板  '))
print(stat(a[a['touched']],  'A2 当日榜 曾触板      '))
print(stat(m[m['tagA'] == 0], 'C  不在榜            '))
print()
print('未触板子集的板块构成：')
print(a[~a['touched']]['board'].value_counts().head(8).to_string())
print()
print('=== 分年 A1 vs C ===')
for y in ('2024','2025','2026'):
    print(y, stat(a[(~a['touched']) & a['date'].str.startswith(y)], ' A1'),
          '||', stat(m[(m['tagA']==0) & m['date'].str.startswith(y)], ' C'))
print()
print('=== A1 按当日涨幅分档（看追高惩罚会不会砍掉它）===')
bins = [(-1,-0.02),(-0.02,0.02),(0.02,0.05),(0.05,0.07),(0.07,0.095),(0.095,1)]
for lo,hi in bins:
    s = a[(~a['touched']) & (a['dret']>lo) & (a['dret']<=hi)]
    if len(s) < 30: 
        print('  dret (%.0f%%,%.0f%%] n=%d 样本不足' % (100*lo,100*hi,len(s))); continue
    print('  dret (%+.0f%%,%+.0f%%] n=%-5d 当日均涨 %+.2f%% | n1 %+.4f%% win %.1f%%' % (
        100*lo, 100*hi, len(s), 100*s['dret'].mean(),
        100*s['r1'].dropna().mean(), 100*(s['r1'].dropna()>0).mean()))
