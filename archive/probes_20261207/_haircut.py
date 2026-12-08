import os, sqlite3
import numpy as np, pandas as pd
os.chdir(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
k = pd.read_sql("select code,date,close,open,volume from kline_cache where date>='2024-10-01'", sqlite3.connect('data/cache/kline_cache.db'))
k = k.sort_values(['code','date']).reset_index(drop=True)
g = k.groupby('code', sort=False)
k['pc'] = g['close'].shift(1)
k['dret'] = k['close']/k['pc']-1
k['o1'] = g['open'].shift(-1)
k['c6'] = g['close'].shift(-6)
u = k[(k['pc']>0)&(k['close']>0)&(k['o1']>0)&(k['c6']>0)&(k['volume']>0)].copy()
u['hold_close'] = u['c6']/u['close']-1
u['hold_open'] = u['c6']/u['o1']-1
for lo, hi in [(0.04,0.06),(0.06,0.08),(0.08,0.095),(0.06,0.095)]:
    p = u[(u['dret']>=lo)&(u['dret']<hi)]
    print('dret %.2f-%.2f  n=%d  buy_Tclose=%+.4f%%  buy_T1open=%+.4f%%  haircut=%+.4f pp' % (lo, hi, len(p), 100*p['hold_close'].mean(), 100*p['hold_open'].mean(), 100*(p['hold_close'].mean()-p['hold_open'].mean())))
