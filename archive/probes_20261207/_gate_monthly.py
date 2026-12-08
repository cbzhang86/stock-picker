import os, sys
sys.path.insert(0, r'C:\Users\Administrator\Documents\stock-picker-v2')
os.chdir(r'C:\Users\Administrator\Documents\stock-picker-v2')
import pandas as pd
from core.market_gate import breadth_series
s = breadth_series()
s.index = pd.to_datetime(s.index)
g = s['breadth'].groupby(s.index.to_period('M'))
rows = []
for per, ser in g:
    rows.append((str(per), len(ser), *[100.0*(ser > t).mean() for t in (0.30, 0.35, 0.40, 0.45)]))
print('month   n   >30%  >35%  >40%  >45%')
for r in rows:
    print('%s %3d  %5.1f %5.1f %5.1f %5.1f' % r)
print()
last = s.tail(20)
print('last20', str(last.index.min().date()), '~', str(last.index.max().date()))
for t in (0.30, 0.35, 0.40, 0.45):
    print('  thr %.2f open days %d/20' % (t, int((last['breadth'] > t).sum())))