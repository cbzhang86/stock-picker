import os, sqlite3
import numpy as np, pandas as pd
os.chdir(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
c = sqlite3.connect('data/cache/backtest_cache.db')
cols = [r[1] for r in c.execute('pragma table_info(backtest_trades)')]
print('trade cols:', cols)
t = pd.read_sql('select * from backtest_trades', c)
r = pd.read_sql('select * from backtest_runs', c)
print('runs cols:', [x[1] for x in c.execute('pragma table_info(backtest_runs)')])
print(r.tail(3).to_string())
c.close()
print('trades', len(t), 'range', t['entry_date'].min() if 'entry_date' in t else '?', t['entry_date'].max() if 'entry_date' in t else '?')
if 'ret' in t: print(t['ret'].describe().round(4).to_dict())
print(t.head(3).to_string())
