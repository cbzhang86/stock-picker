import os, sqlite3
import numpy as np, pandas as pd
os.chdir(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
k = pd.read_sql("select code,date,open,high,low,close,volume,amount from kline_cache where date>='2024-10-01'", sqlite3.connect('data/cache/kline_cache.db'))
k = k.sort_values(['code','date']).reset_index(drop=True)
g = k.groupby('code', sort=False)
k['preclose'] = g['close'].shift(1)
k['dret'] = k['close']/k['preclose']-1.0
k['o1'] = g['open'].shift(-1)
k['c5'] = g['close'].shift(-5)
k['c6'] = g['close'].shift(-6)
ok = (k['preclose']>0)&(k['close']>0)&(k['volume']>0)&k['o1'].notna()
u = k[ok].copy()
u['gap1'] = u['o1']/u['close']-1.0
u['hold_close_t0'] = u['c5']/u['close']-1.0
u['hold_open_t1'] = u['c6']/u['o1']-1.0
print('universe rows', len(u))
print()
print('=== overnight gap: close(T) -> open(T+1), by intraday strength ===')
bins = [-1,-0.05,-0.02,0.0,0.02,0.04,0.06,0.08,0.095]
u['bk'] = pd.cut(u['dret'], bins)
for iv, sub in u.groupby('bk', observed=True):
    s = sub['gap1'].replace([np.inf,-np.inf],np.nan).dropna()
    if len(s)<500: continue
    print('  dret %-12s n=%-7d gap mean=%+.4f%% median=%+.4f%% p(gap>0)=%5.2f%%' % (str(iv), len(s), 100*s.mean(), 100*s.median(), 100.0*(s>0).mean()))
print()
print('=== 5-day hold: buy at T close (what we actually do) vs buy at T+1 open (what backtest does) ===')
for iv, sub in u.groupby('bk', observed=True):
    a = sub['hold_close_t0'].replace([np.inf,-np.inf],np.nan).dropna()
    b = sub['hold_open_t1'].replace([np.inf,-np.inf],np.nan).dropna()
    if len(a)<500: continue
    print('  dret %-12s n=%-7d close_t0=%+.4f%%  open_t1=%+.4f%%  diff=%+.4f pp' % (str(iv), len(a), 100*a.mean(), 100*b.mean(), 100*(a.mean()-b.mean())))
print()
print('=== worst case: names that were up >6%% on T (our typical pick) ===')
p = u[u['dret']>0.06]
print('n=%d  gap mean=%+.4f%%  p10=%+.3f%%  p90=%+.3f%%  share gap>2%%: %.2f%%' % (len(p), 100*p['gap1'].mean(), 100*p['gap1'].quantile(.1), 100*p['gap1'].quantile(.9), 100.0*(p['gap1']>0.02).mean()))
print('close_t0 5d %+.4f%%  vs  open_t1 5d %+.4f%%' % (100*p['hold_close_t0'].dropna().mean(), 100*p['hold_open_t1'].dropna().mean()))
