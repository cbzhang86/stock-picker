# -*- coding: utf-8 -*-
"""修正上一版映射错误：上一版把「昨日在榜」错误地标到了榜日当天那行，
量到的其实是涨停那一天自身的涨幅（所以 100% 胜率、+10.5%，不可执行）。
正确做法：hot 行的日期 D 表示「D 日在榜」；可执行的买点是 D 的收盘（当天 14:5x），
前视的买点是 D-1 的收盘。这里给出三种口径的对照。"""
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
g = kl.groupby('code')['close']
kl['prev'] = g.shift(1)
kl['up_lim'] = kl['prev'] * 1.095
kl['sealed'] = kl['close'] >= kl['up_lim']
for n in (1, 3, 5):
    kl['r%d' % n] = g.shift(-n) / kl['close'] - 1

dates = sorted(kl['date'].unique())
nxt = {dates[i]: dates[i+1] for i in range(len(dates)-1)}

# 口径 A：D 日在榜，买 D 收盘（14:46 已知名单，尾盘买入）→ 正确/可执行
A = hot.rename(columns={'date':'date'}).assign(tagA=1)[['date','code','tagA']]
# 口径 B：D 日在榜的人，若等到 D+1 收盘才买（滞后一天）
B = hot.copy(); B['date'] = B['date'].map(nxt); B = B.dropna(subset=['date'])
B = B.assign(tagB=1)[['date','code','tagB']]

m = kl.merge(A, on=['date','code'], how='left').merge(B, on=['date','code'], how='left')
m['tagA'] = m['tagA'].fillna(0).astype(int)
m['tagB'] = m['tagB'].fillna(0).astype(int)
m = m[m['prev'] > 0]

def stat(sub, label):
    parts = [label]
    for n in (1, 3, 5):
        s = sub['r%d' % n].dropna()
        if len(s) < 50:
            parts.append('n%d 样本%d不足' % (n, len(s))); continue
        parts.append('n%d %+.4f%% (win %.1f%%, n=%d)' % (n, 100*s.mean(), 100*(s>0).mean(), len(s)))
    return ' | '.join(parts)

print('买入口径：T 日收盘买入，持有到 T+n 收盘')
print(stat(m[(m['tagA']==1) & (~m['sealed'])], 'A1 当日榜 且当日未封板 '))
print(stat(m[(m['tagA']==1) & (m['sealed'])],  'A2 当日榜 且当日封涨停 '))
print(stat(m[(m['tagB']==1) & (~m['sealed'])], 'B  昨日榜 隔日买     '))
print(stat(m[(m['tagA']==0) & (m['tagB']==0)], 'C  两榜都不在        '))
print()
print('=== 分年 A1（当日榜且未封板）vs C ===')
for y in ('2024','2025','2026'):
    print(y, stat(m[(m['tagA']==1)&(~m['sealed'])&m['date'].str.startswith(y)], ' A1'),
          '||', stat(m[(m['tagA']==0)&(m['tagB']==0)&m['date'].str.startswith(y)], ' C'))
print()
print('=== 全部热榜票（含封板）当年当日涨幅分布 ===')
a = m[m['tagA']==1]
print('当日涨幅 mean %.2f%%  median %.2f%%  >=9.5%% 占 %.1f%%' % (
    100*(a['close']/a['prev']-1).mean(), 100*(a['close']/a['prev']-1).median(),
    100*(a['close']/a['prev']-1 >= 0.095).mean()))
