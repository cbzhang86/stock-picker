import os, sys
ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
sys.path.insert(0, ROOT)
import numpy as np, pandas as pd
from core.market_gate import breadth_series
raw = breadth_series(lookback_days=20, min_codes=200)
print('type', type(raw).__name__)
if isinstance(raw, pd.DataFrame):
    print('cols', list(raw.columns), 'shape', raw.shape)
    col = 'breadth' if 'breadth' in raw.columns else raw.columns[-1]
    s = pd.Series(np.asarray(raw[col], dtype=float), index=[str(x) for x in raw.index])
else:
    s = pd.Series(np.asarray(raw, dtype=float), index=[str(x) for x in raw.index])
v = s.replace([np.inf, -np.inf], np.nan).dropna()
print('non-null days %d p50 %.3f p90 %.3f' % (len(v), float(v.quantile(.5)), float(v.quantile(.9))))
same = (v > 0.40)
lag = same.shift(1)
df = pd.DataFrame({'b': v, 'same': same.astype(float), 'lag': lag}).dropna()
print('days compared', len(df))
d_ = df[df['same'] != df['lag']]
print('decision differs on %d days = %.1f%%' % (len(d_), 100.0*len(d_)/len(df)))
print('  lag OPEN but today closed: %d' % int(((df['lag'] == 1) & (df['same'] == 0)).sum()))
print('  lag CLOSED but today open: %d' % int(((df['lag'] == 0) & (df['same'] == 1)).sum()))
print('same-day open rate %.1f%%  lagged open rate %.1f%%' % (100*df['same'].mean(), 100*df['lag'].mean()))
def tier(b):
    if b >= 0.65: return 3
    if b >= 0.55: return 2
    return 1
t_same = v.map(tier); t_lag = t_same.shift(1)
td = pd.DataFrame({'s': t_same, 'l': t_lag}).dropna()
print('tier same dist', {int(k): int(x) for k, x in t_same.value_counts().items()})
print('tier differs on %d days = %.1f%%' % (int((td['s'] != td['l']).sum()), 100.0*(td['s'] != td['l']).mean()))
print('tier mean same %.3f vs lag %.3f' % (float(td['s'].mean()), float(td['l'].mean())))
print('last 8:'); print(df.tail(8).to_string())