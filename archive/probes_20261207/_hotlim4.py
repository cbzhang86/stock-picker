# -*- coding: utf-8 -*-
"""上一版在 merge 之后才用旧的 groupby 对象做 shift，索引错位，收益被放大到 400%。
这里严格在纯 kline 表上算完所有字段再 merge。"""
import os, sqlite3
import pandas as pd
import numpy as np

ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
FDB = os.path.join(ROOT, 'data', 'cache', 'factor_daily.db')
KDB = os.path.join(ROOT, 'data', 'cache', 'kline_cache.db')

fc = sqlite3.connect('file:%s?mode=ro' % FDB.replace('\\','/'), uri=True)
hot = pd.read_sql_query('SELECT DISTINCT date, code FROM hot_stocks', fc)
hot['date'] = hot['date'].astype(str); hot['code'] = hot['code'].astype(str).str.zfill(6)
fc.close()

kc = sqlite3.connect('file:%s?mode=ro' % KDB.replace('\\','/'), uri=True)
kl = pd.read_sql_query('SELECT code,date,high,low,close,volume FROM kline_cache', kc); kc.close()
kl['date'] = kl['date'].astype(str)
kl = kl[(kl['close'] > 0) & (kl['high'] > 0) & (kl['volume'] > 0)].copy()
kl.sort_values(['code','date'], inplace=True)
kl.reset_index(drop=True, inplace=True)

gb = kl.groupby('code', sort=False)
kl['prev'] = gb['close'].shift(1)
for n in (1, 3, 5):
    kl['fwd%d' % n] = gb['close'].shift(-n)
kl['dret'] = kl['close']/kl['prev'] - 1
kl['r1'] = kl['fwd1']/kl['close'] - 1
kl['r3'] = kl['fwd3']/kl['close'] - 1
kl['r5'] = kl['fwd5']/kl['close'] - 1

ceil = kl.groupby('code')['dret'].quantile(0.999)
def infer(v):
    if not np.isfinite(v): return 0.10
    if v < 0.07: return 0.05
    if v < 0.15: return 0.10
    return 0.20
kl['lim'] = kl['code'].map(ceil.apply(infer))
kl['touched'] = kl['high'] >= kl['prev']*(1 + kl['lim'])*0.999

kl['tagA'] = kl.merge(hot.assign(tagA=1)[['date','code','tagA']],
                      on=['date','code'], how='left')['tagA'].fillna(0).astype(int)
m = kl[kl['prev'] > 0]
a = m[m['tagA'] == 1]

def stat(sub, label):
    parts = [label]
    for n in (1,3,5):
        s = sub['r%d' % n].dropna()
        if len(s) < 50:
            parts.append('n%d 样本%d不足' % (n, len(s))); continue
        parts.append('n%d %+.4f%% (win %.1f%%, n=%d)' % (n, 100*s.mean(), 100*(s>0).mean(), len(s)))
    return ' | '.join(parts)

print('热榜票 %d 行（涨跌停宽度：10%% %d / 20%% %d / 5%% %d 只）' % (
    len(a), *(kl['lim'].value_counts().get(x, 0) for x in (0.10, 0.20, 0.05))))
print('  全天曾触板 %.2f%%  未触板 %.2f%% (n=%d)' % (
    100*a['touched'].mean(), 100*(~a['touched']).mean(), (~a['touched']).sum()))
print('  未触板子集宽度构成:', {k: int(v) for k, v in a[~a['touched']]['lim'].value_counts().items()})
print('  未触板子集当日涨幅 mean %+.2f%% median %+.2f%%' % (
    100*a[~a['touched']]['dret'].mean(), 100*a[~a['touched']]['dret'].median()))
print()
print('买入口径：T 日收盘买入（实盘 14:53-14:57），持有到 T+n 收盘')
print(stat(a, 'A  当日榜 全部        '))
print(stat(a[~a['touched']], 'A1 当日榜 未触板      '))
print(stat(a[a['touched']],  'A2 当日榜 触板(买不进)'))
print(stat(m[m['tagA'] == 0], 'C  不在榜            '))
print()
print('=== A1 分年 ===')
for y in ('2024','2025','2026'):
    print(y, stat(a[(~a['touched']) & a['date'].str.startswith(y)], ' A1'),
          '||', stat(m[(m['tagA']==0) & m['date'].str.startswith(y)], ' C'))
print()
print('=== 形态对照：当日涨幅落在同一档（未触板）时，在榜 vs 不在榜 ===')
for lo, hi in ((0.0,0.02),(0.02,0.05),(0.05,0.07),(0.07,0.095)):
    band = (m['dret']>lo)&(m['dret']<=hi)&(~m['touched'])
    for tag, lbl in ((1,'在榜'),(0,'不在榜')):
        s = m[band & (m['tagA']==tag)]['r1'].dropna()
        if len(s) < 50: continue
        print('  dret(%+.0f%%,%+.0f%%] %-3s n=%-6d r1 %+.4f%% win %.1f%%' % (
            100*lo,100*hi,lbl,len(s),100*s.mean(),100*(s>0).mean()))
