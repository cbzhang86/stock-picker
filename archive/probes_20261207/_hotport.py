# -*- coding: utf-8 -*-
"""A1 形态能不能变成一个策略？——组合层模拟，含 0.2% 单边成本。
若年化荒谬（>200%）说明是前视；若温和，说明值得单独立项。"""
import os, sqlite3
import pandas as pd
import numpy as np

ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
FDB = os.path.join(ROOT, 'data', 'cache', 'factor_daily.db')
KDB = os.path.join(ROOT, 'data', 'cache', 'kline_cache.db')

fc = sqlite3.connect('file:%s?mode=ro' % FDB.replace('\\','/'), uri=True)
cols = [r[1] for r in fc.execute('PRAGMA table_info(hot_stocks)')]
print('hot_stocks 列:', cols)
print('样本:', fc.execute('SELECT * FROM hot_stocks LIMIT 3').fetchall())
hot = pd.read_sql_query('SELECT DISTINCT date, code FROM hot_stocks', fc)
hot['date'] = hot['date'].astype(str); hot['code'] = hot['code'].astype(str).str.zfill(6)
fc.close()

kc = sqlite3.connect('file:%s?mode=ro' % KDB.replace('\\','/'), uri=True)
kl = pd.read_sql_query('SELECT code,date,high,low,close,volume FROM kline_cache', kc); kc.close()
kl['date'] = kl['date'].astype(str)
kl = kl[(kl['close'] > 0) & (kl['high'] > 0) & (kl['volume'] > 0)].copy()
kl.sort_values(['code','date'], inplace=True); kl.reset_index(drop=True, inplace=True)
gb = kl.groupby('code', sort=False)
kl['prev'] = gb['close'].shift(1)
for n in (1,5):
    kl['fwd%d' % n] = gb['close'].shift(-n)
kl['dret'] = kl['close']/kl['prev'] - 1
ceil = kl.groupby('code')['dret'].quantile(0.999)
def infer(v):
    if not np.isfinite(v): return 0.10
    if v < 0.07: return 0.05
    if v < 0.15: return 0.10
    return 0.20
kl['lim'] = kl['code'].map(ceil.apply(infer))
kl['touched'] = kl['high'] >= kl['prev']*(1+kl['lim'])*0.999
kl['tagA'] = kl.merge(hot.assign(tagA=1)[['date','code','tagA']], on=['date','code'], how='left')['tagA'].fillna(0).astype(int)

A = kl[(kl['tagA']==1) & (~kl['touched']) & (kl['prev']>0)].copy()
A['ret5'] = A['fwd5']/A['close'] - 1
A = A[A['ret5'].notna() & (A['dret'] <= 0.07)]   # 只保留不会被追高惩罚砍掉的
daily = A.groupby('date')['ret5'].mean()
print()
print('A1（未触板、当日涨幅<=7%）每日等权 5 日持有：')
print('  交易日 %d 天，日均只数 %.2f' % (len(daily), A.groupby('date').size().mean()))
cost = 0.004  # 双边 0.2%+0.2%
daily_net = daily - cost
print('  单笔毛 %+.4f%%  净 %+.4f%%  胜率 %.1f%%' % (100*daily.mean(), 100*daily_net.mean(), 100*(daily_net>0).mean()))
n = len(daily); ann = (1+daily_net.mean())**(242/5) - 1
print('  按 5 日一轮复利折算年化 %+.1f%%' % (100*ann))
print('  逐笔年化（242/5 轮）：%+.1f%%' % (100*( (1+daily_net.mean())**(242.0/5) - 1)))
print('  日序列 std %.4f%% → 折算年化波动 %.1f%%' % (100*daily.std(), 100*daily.std()*np.sqrt(242/5)))
print()
print('分年净收益（每轮）：')
for y in ('2024','2025','2026'):
    s = daily[daily.index.str.startswith(y)] - cost
    print('  %s: 轮数 %d  均值 %+.4f%%  胜率 %.1f%%' % (y, len(s), 100*s.mean(), 100*(s>0).mean()))
