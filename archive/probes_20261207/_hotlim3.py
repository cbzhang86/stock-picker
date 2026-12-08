# -*- coding: utf-8 -*-
"""前几版用统一涨停阈值，把 ST（±5%）误当「未触板、买得到」——A1 子集的当日涨幅
几乎全在 4.8~5.1%，正是 ST 的 5% 涨停。这里先用每只票的历史涨幅上界推断它的涨跌停宽度，
再判「当日是否触板」。"""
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
g = kl.groupby('code')['close']
kl['prev'] = g.shift(1)
kl['dret'] = kl['close']/kl['prev'] - 1
kl['hiret'] = kl['high']/kl['prev'] - 1

# 每只票的历史涨幅上界 → 推断涨跌停宽度
ceil = kl.groupby('code')['dret'].quantile(0.999).rename('ceil99')
def infer_limit(v):
    if not np.isfinite(v): return 0.10
    if v < 0.07: return 0.05
    if v < 0.15: return 0.10
    return 0.20
lim = ceil.apply(infer_limit).rename('lim')
print('按历史涨幅上界推断的涨跌停宽度分布：')
print(lim.value_counts().to_string())
print()
kl = kl.merge(lim, on='code', how='left')
kl['cap'] = kl['prev']*(1 + kl['lim'])
kl['touched'] = kl['high'] >= kl['cap']*0.999
kl['r1'] = g.shift(-1)/kl['close'] - 1
kl['r3'] = g.shift(-3)/kl['close'] - 1
kl['r5'] = g.shift(-5)/kl['close'] - 1

m = kl.merge(hot.assign(tagA=1)[['date','code','tagA']], on=['date','code'], how='left')
m['tagA'] = m['tagA'].fillna(0).astype(int)
m = m[m['prev'] > 0]
a = m[m['tagA'] == 1]

def stat(sub, label):
    parts = [label]
    for n in (1,3,5):
        s = sub['r%d' % n].dropna()
        if len(s) < 50:
            parts.append('n%d 样本%d不足' % (n, len(s))); continue
        parts.append('n%d %+.4f%% (win %.1f%%, n=%d)' % (n, 100*s.mean(), 100*(s>0).mean(), len(s)))
    return ' | '.join(parts)

print('热榜票 %d 行' % len(a))
print('  收盘封板 %.2f%%  全天曾触板 %.2f%%  全天未触板 %.2f%% (n=%d)' % (
    100*a['touched'].mean(), 100*a['touched'].mean(), 100*(~a['touched']).mean(), (~a['touched']).sum()))
print('  未触板子集的涨跌停宽度构成：', dict(a[~a['touched']]['lim'].value_counts()))
print()
print('买入口径：T 日收盘买入（实盘 14:53-14:57），持有到 T+n 收盘')
print(stat(a, 'A  当日榜 全部       '))
print(stat(a[~a['touched']], 'A1 当日榜 未触板     '))
print(stat(a[a['touched']], 'A2 当日榜 触板(买不进)'))
print(stat(m[m['tagA']==0], 'C  不在榜           '))
print()
print('=== A1 分年 ===')
for y in ('2024','2025','2026'):
    print(y, stat(a[(~a['touched']) & a['date'].str.startswith(y)], ' A1'),
          '||', stat(m[(m['tagA']==0) & m['date'].str.startswith(y)], ' C'))
print()
per = a[~a['touched']].groupby('date').size()
print('A1 每日只数：%d 天，日均 %.2f，中位 %d，max %d' % (len(per), per.mean(), per.median(), per.max()))
