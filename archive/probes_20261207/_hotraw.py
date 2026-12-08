# -*- coding: utf-8 -*-
"""A1 的 r1 分布异常（中位 +3.00%、p99 +5.56%、上限疑似封顶），先查原始行。"""
import os, sqlite3
import pandas as pd

ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
FDB = os.path.join(ROOT, 'data', 'cache', 'factor_daily.db')
KDB = os.path.join(ROOT, 'data', 'cache', 'kline_cache.db')

fc = sqlite3.connect('file:%s?mode=ro' % FDB.replace('\\','/'), uri=True)
hot = pd.read_sql_query('SELECT date, code, name FROM hot_stocks', fc); fc.close()
hot['date'] = hot['date'].astype(str); hot['code'] = hot['code'].astype(str).str.zfill(6)

kc = sqlite3.connect('file:%s?mode=ro' % KDB.replace('\\','/'), uri=True)
kl = pd.read_sql_query('SELECT code,date,open,high,low,close,volume FROM kline_cache', kc); kc.close()
kl['date'] = kl['date'].astype(str)
print('kline 行数 %d  唯一 (code,date) %d  → 重复 %d' % (
    len(kl), len(kl.drop_duplicates(['code','date'])),
    len(kl) - len(kl.drop_duplicates(['code','date']))))

kl = kl[(kl['close'] > 0) & (kl['high'] > 0) & (kl['volume'] > 0)].copy()
kl.sort_values(['code','date'], inplace=True)
kl['board'] = kl['code'].str[:3]
kl['lim'] = kl['board'].map(lambda b: 0.195 if b in ('300','301','688') else 0.095)
g = kl.groupby('code')['close']
kl['prev'] = g.shift(1)
kl['next_close'] = g.shift(-1)
kl['next_date'] = kl.groupby('code')['date'].shift(-1)
kl['dret'] = kl['close']/kl['prev'] - 1
kl['touched'] = kl['high'] >= kl['prev']*(1+kl['lim'])*0.999
kl['r1'] = kl['next_close']/kl['close'] - 1

m = kl.merge(hot.assign(tagA=1)[['date','code','tagA']], on=['date','code'], how='left')
m['tagA'] = m['tagA'].fillna(0).astype(int)
a1 = m[(m['tagA']==1) & (~m['touched']) & m['prev'].notna() & m['next_close'].notna()]
print('A1 n=%d  r1 max %.2f%%  min %.2f%%' % (len(a1), 100*a1['r1'].max(), 100*a1['r1'].min()))
print(a1['r1'].describe().apply(lambda v: round(100*v, 3)).to_string())
print()
print('r1 直方（桶宽 1%）:')
h = pd.cut(a1['r1'], bins=[-1,-0.1,-0.05,-0.02,0,0.02,0.03,0.04,0.05,0.06,0.07,0.08,0.1,1])
print(h.value_counts().sort_index().to_string())
print()
print('样本 12 行：')
print(a1.sample(12, random_state=1)[['date','next_date','code','prev','close','next_close','dret','r1']].to_string(index=False))
print()
# 检查 next_date 是否就是紧接的下一交易日
print('next_date - date 间隔分布（自然日）:')
d1 = pd.to_datetime(a1['date']); d2 = pd.to_datetime(a1['next_date'])
print((d2-d1).dt.days.value_counts().head(8).to_string())
