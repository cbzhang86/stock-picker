# -*- coding: utf-8 -*-
"""判定 hot_theme 的收益是不是前视偏差：
  A 当日榜（T 日在榜）→ 14:46 能否知道？如果榜单是收盘后口径，就是前视。
  B 昨日榜（T-1 日在榜）→ 14:46 一定知道，完全可执行。
对照两者在同一买入口径（T 收盘买入）下的差异。"""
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

dates = sorted(kl['date'].unique())
prev_of = {d: dates[i-1] for i, d in enumerate(dates) if i > 0}

g = kl.groupby('code')['close']
kl['prev'] = g.shift(1)
kl['up_lim'] = kl['prev'] * 1.095
kl['sealed'] = kl['close'] >= kl['up_lim']
for n in (1, 3, 5):
    kl['r%d' % n] = g.shift(-n) / kl['close'] - 1

today = hot.rename(columns={'date': 'd'})
today = today.assign(date=today['d'], tag_today=1)[['date','code','tag_today']]
yest = hot.rename(columns={'date': 'd'})
yest['date'] = yest['d'].map(prev_of)
yest = yest.dropna(subset=['date']).assign(tag_yest=1)[['date','code','tag_yest']]

m = kl.merge(today, on=['date','code'], how='left').merge(yest, on=['date','code'], how='left')
m['tag_today'] = m['tag_today'].fillna(0).astype(int)
m['tag_yest'] = m['tag_yest'].fillna(0).astype(int)
m = m[m['prev'] > 0]

def stat(sub, label):
    parts = [label]
    for n in (1, 3, 5):
        s = sub['r%d' % n].dropna()
        if len(s) < 50:
            parts.append('n%d 样本%d不足' % (n, len(s))); continue
        parts.append('n%d %+.4f%% (win %.1f%%, n=%d)' % (n, 100*s.mean(), 100*(s>0).mean(), len(s)))
    return ' | '.join(parts)

print('口径：T 日收盘买入，持有到 T+n 收盘')
print(stat(m[m['tag_today'] == 1], 'A 当日榜(收盘口径?)   '))
print(stat(m[(m['tag_today'] == 1) & (~m['sealed'])], 'A 当日榜 未封板       '))
print(stat(m[m['tag_yest'] == 1], 'B 昨日榜(14:46 可执行)'))
print(stat(m[(m['tag_yest'] == 1) & (~m['sealed'])], 'B 昨日榜 未封板       '))
print(stat(m[(m['tag_today'] == 0) & (m['tag_yest'] == 0)], 'C 两榜都不在         '))
print()
print('两榜交集 %d 行；昨日在榜且今日仍在榜占昨日榜 %.2f%%' % (
    ((m['tag_today']==1)&(m['tag_yest']==1)).sum(),
    100.0*(m[(m['tag_yest']==1)]['tag_today']).mean()))
print()
print('=== 分年：昨日榜 未封板 vs 两榜都不在 ===')
for y in ('2024','2025','2026'):
    yy = m[(m['tag_yest']==1) & (~m['sealed']) & m['date'].str.startswith(y)]
    cc = m[(m['tag_today']==0) & (m['tag_yest']==0) & m['date'].str.startswith(y)]
    print(y, stat(yy, ' 昨日榜'), '||', stat(cc, ' 不在榜'))
