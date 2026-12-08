# -*- coding: utf-8 -*-
"""关键：hot 票里「没被追高惩罚打掉」的那部分（当日涨幅 <7%）还有没有 alpha？"""
import os, sqlite3, sys
import pandas as pd

ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
FDB = os.path.join(ROOT, 'data', 'cache', 'factor_daily.db')
KDB = os.path.join(ROOT, 'data', 'cache', 'kline_cache.db')

fc = sqlite3.connect('file:%s?mode=ro' % FDB.replace('\\', '/'), uri=True)
hot = pd.read_sql_query('SELECT date, code FROM hot_stocks', fc)
fc.close()
hot['date'] = hot['date'].astype(str); hot['code'] = hot['code'].astype(str).str.zfill(6)

kc = sqlite3.connect('file:%s?mode=ro' % KDB.replace('\\', '/'), uri=True)
kl = pd.read_sql_query('SELECT code, date, open, close FROM kline_cache', kc)
kc.close()
kl['date'] = kl['date'].astype(str)
kl = kl[(kl['close'] > 0) & (kl['open'] > 0)].copy()
kl.sort_values(['code', 'date'], inplace=True)
g = kl.groupby('code')
kl['dret'] = g['close'].pct_change()
kl['open1'] = g['open'].shift(-1)
for n in ('1', '3', '5'):
    kl['oc' + n] = g['close'].shift(-int(n)) / kl['open1'] - 1

m = hot.merge(kl[['code','date','dret','open1','oc1','oc3','oc5']], on=['code','date'], how='inner')

def stat(df, col):
    s = df[col].dropna()
    if not len(s): return 'n=0'
    return 'n=%d 均值%+.4f%% 胜率%.2f%%' % (len(s), 100*s.mean(), 100*(s>0).mean())

base = m[(m['open1'] > 0)]
print('全部 hot 可买行 %d' % len(base))
print('--- hot 当日涨幅分布')
for lo, hi, lab in ((-1, 0.02, '<2%'), (0.02, 0.05, '2~5%'), (0.05, 0.07, '5~7%'),
                    (0.07, 0.095, '7~9.5%'), (0.095, 1, '>=9.5% 涨停')):
    sub = base[(base['dret'] >= lo) & (base['dret'] < hi)]
    print('  %s: %d 行 (%.2f%%)  持有5日 %s' % (lab, len(sub), 100.0*len(sub)/len(base), stat(sub, 'oc5')))

print('--- 未被追高惩罚的子集（当日涨幅 <7%，chase_penalty=0）')
surv = base[base['dret'] < 0.07]
print('  n=%d (%.2f%% of hot 可买行)' % (len(surv), 100.0*len(surv)/len(base)))
print('  持有1日 ' + stat(surv, 'oc1'))
print('  持有3日 ' + stat(surv, 'oc3'))
print('  持有5日 ' + stat(surv, 'oc5'))
u = kl[(kl['open1'] > 0) & (kl['dret'] < 0.07)]
print('  同期全宇宙(同样 dret<7%) 持有1日 ' + stat(u, 'oc1'))
print('  同期全宇宙(同样 dret<7%) 持有3日 ' + stat(u, 'oc3'))
print('  同期全宇宙(同样 dret<7%) 持有5日 ' + stat(u, 'oc5'))

print('--- 覆盖率：hot 票在「可打分宇宙」里占比')
days = kl['date'].nunique()
n_univ = len(kl)
print('  hot 行 %d / 日线行 %d = %.4f%%' % (len(hot), n_univ, 100.0*len(hot)/n_univ))
print('  hot 可执行 %d 行 / 696 天 = 每天约 %.2f 只' % (len(base), len(base)/696.0))
print('  未被惩罚 %d 行 / 696 天 = 每天约 %.2f 只' % (len(surv), len(surv)/696.0))
print('--- 分年 未惩罚子集 持有5日')
for y in ('2024', '2025', '2026'):
    h = surv[surv['date'].str.startswith(y)]['oc5'].dropna()
    a = u[u['date'].str.startswith(y)]['oc5'].dropna()
    if len(h) and len(a):
        print('  %s HOT %+.4f%% (n=%d) vs UNIV %+.4f%% edge %+.4fpp'
              % (y, 100*h.mean(), len(h), 100*a.mean(), 100*(h.mean()-a.mean())))
