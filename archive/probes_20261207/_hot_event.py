import os, sys, sqlite3
import numpy as np, pandas as pd
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(ROOT)
con = sqlite3.connect('data/cache/kline_cache.db')
k = pd.read_sql("select code,date,open,high,low,close,volume from kline_cache where date>='2024-01-01'", con)
con.close()
con2 = sqlite3.connect('data/cache/factor_daily.db')
h = pd.read_sql("select date,code from hot_stocks where date>='2024-01-01'", con2)
con2.close()
print('kline rows', len(k), 'codes', k.code.nunique(), 'days', k.date.nunique())
print('hot rows', len(h), 'days', h.date.nunique(), 'codes', h.code.nunique())
k = k.sort_values(['code','date']).reset_index(drop=True)
g = k.groupby('code', sort=False)
k['preclose'] = g['close'].shift(1)
k['dret'] = k['close']/k['preclose']-1.0
k['gap1'] = g['open'].shift(-1)/k['close']-1.0
k['n1'] = g['close'].shift(-1)/g['open'].shift(-1)-1.0
k['n2'] = g['close'].shift(-2)/g['open'].shift(-1)-1.0
k['n3'] = g['close'].shift(-3)/g['open'].shift(-1)-1.0
k['n5'] = g['close'].shift(-5)/g['open'].shift(-1)-1.0
k['keep'] = (k['volume']>0) & k['n1'].notna()
uni = k[k['keep']]
m = k.merge(h, on=['date','code'], how='inner')
print('hot matched rows', len(m))
trad = m[(m['dret']<0.095) & (m['gap1']<0.095)]
print()
print('--- hot list size per day ---')
print(m.groupby('date').size().describe().round(1).to_dict())
print()
print('--- hot stocks: how many already limit-up on day D ---')
print('dret>=9.5%%: %.1f%%  count %d / %d' % (100.0*float((m['dret']>=0.095).mean()), int((m['dret']>=0.095).sum()), len(m)))
print('mean dret on D for hot: %.3f%%  median %.3f%%' % (100*m['dret'].mean(), 100*m['dret'].median()))
print('universe mean dret on D: %.3f%%' % (100*uni['dret'].mean()))
print()
print('--- BUY NEXT DAY AT OPEN (the only executable lag) ---')
def stat(df, col, label):
    s = df[col].dropna()
    if len(s)==0: print(label, 'empty'); return
    print('%-28s n=%-7d mean=%+.3f%% median=%+.3f%% hit=%5.1f%% p05=%+.2f%% p95=%+.2f%%' % (label, len(s), 100*s.mean(), 100*s.median(), 100.0*(s>0).mean(), 100*s.quantile(.05), 100*s.quantile(.95)))
stat(trad, 'n1', 'HOT tradeable n1')
stat(uni, 'n1', 'UNIVERSE n1')
stat(m, 'n1', 'HOT all(no filter) n1')
stat(trad, 'n3', 'HOT tradeable n3')
stat(uni, 'n3', 'UNIVERSE n3')
stat(trad, 'n5', 'HOT tradeable n5')
stat(uni, 'n5', 'UNIVERSE n5')
print()
print('--- by year (tradeable hot, n1) ---')
trad2 = trad.copy(); trad2['yr'] = trad2['date'].str[:4]; uni2 = uni.copy(); uni2['yr'] = uni2['date'].str[:4]
for y in sorted(trad2['yr'].unique()):
    a = trad2[trad2['yr']==y]['n1'].dropna(); b = uni2[uni2['yr']==y]['n1'].dropna()
    if len(a)<5: continue
    print('%s hot n=%-5d mean=%+.3f%% hit=%5.1f%% | uni mean=%+.3f%% | diff=%+.3f pp' % (y, len(a), 100*a.mean(), 100*(a>0).mean(), 100*b.mean(), 100*(a.mean()-b.mean())))
print()
print('--- COUNTERFACTUAL: exclude hot list from universe ---')
key = set(zip(m['date'], m['code']))
mask = [ (d,c) in key for d,c in zip(uni['date'], uni['code']) ]
ex = uni[~np.array(mask)]
stat(uni, 'n1', 'UNIVERSE all n1')
stat(ex, 'n1', 'UNIVERSE minus hot n1')
print()
print('--- snapshots in intraday_quotes_v5 ---')
c2 = sqlite3.connect('data/cache/intraday_quotes_v5.db')
for r in c2.execute('select received_at,expected_codes,received_codes,decision_eligible from intraday_snapshots_v5 order by received_at'): print('  ', r)
c2.close()
