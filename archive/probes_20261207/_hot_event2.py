import os, sqlite3
import numpy as np, pandas as pd
os.chdir(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
k = pd.read_sql("select code,date,open,high,low,close,volume from kline_cache where date>='2024-01-01'", sqlite3.connect('data/cache/kline_cache.db'))
h = pd.read_sql("select date,code from hot_stocks where date>='2024-01-01'", sqlite3.connect('data/cache/factor_daily.db'))
k = k.sort_values(['code','date']).reset_index(drop=True)
g = k.groupby('code', sort=False)
k['preclose'] = g['close'].shift(1)
k['dret'] = k['close']/k['preclose']-1.0
k['o1'] = g['open'].shift(-1)
k['c1'] = g['close'].shift(-1)
k['c3'] = g['close'].shift(-3)
k['c5'] = g['close'].shift(-5)
ok = (k['preclose']>0)&(k['close']>0)&(k['o1']>0)&(k['volume']>0)&k['preclose'].notna()&k['o1'].notna()
k['gap1'] = k['o1']/k['close']-1.0
k['n1'] = k['c1']/k['o1']-1.0
k['n3'] = k['c3']/k['o1']-1.0
k['n5'] = k['c5']/k['o1']-1.0
uni = k[ok]
m = k.merge(h, on=['date','code'], how='inner')
def rep(df, col, label):
    s = df[col].replace([np.inf,-np.inf], np.nan).dropna()
    if len(s)<10: print(label,'n too small'); return
    print('%-30s n=%-7d mean=%+.4f%% median=%+.4f%% hit=%5.2f%% p25=%+.3f%% p75=%+.3f%%' % (label,len(s),100*s.mean(),100*s.median(),100.0*(s>0).mean(),100*s.quantile(.25),100*s.quantile(.75)))
trad = m[(m['preclose']>0)&(m['o1']>0)&(m['volume']>0)&(m['dret']<0.095)&(m['gap1']<0.095)]
print('hot raw rows', len(m), '| strict tradeable', len(trad), '| ratio %.1f%%' % (100.0*len(trad)/len(m)))
print()
print('=== executable from D+1 OPEN ===')
for col in ['n1','n3','n5']:
    rep(trad, col, 'HOT '+col)
    rep(uni, col, 'UNIVERSE '+col)
print()
print('=== by year: HOT n1 / UNIVERSE n1 ===')
trad2 = trad.copy(); trad2['yr']=trad2['date'].str[:4]
uni2 = uni.copy(); uni2['yr']=uni2['date'].str[:4]
for y in sorted(set(trad2['yr'])):
    a=trad2[trad2['yr']==y]['n1'].replace([np.inf,-np.inf],np.nan).dropna(); b=uni2[uni2['yr']==y]['n1'].replace([np.inf,-np.inf],np.nan).dropna()
    if len(a)<30: continue
    print('%s  HOT n=%-5d mean=%+.4f%% hit=%5.2f%%  |  UNI n=%-7d mean=%+.4f%% hit=%5.2f%%  |  edge=%+.4f pp' % (y,len(a),100*a.mean(),100*(a>0).mean(),len(b),100*b.mean(),100*(b>0).mean(),100*(a.mean()-b.mean())))
print()
print('=== hot list membership -> what score would it get? (production hot_theme only 50/70) ===')
print('share of hot rows already limit-up on D: %.2f%%' % (100.0*(m['dret']>=0.095).mean()))
print('hot dret mean on D: %+.3f%%   universe: %+.4f%%' % (100*m['dret'].mean(), 100*uni['dret'].mean()))
print()
print('=== counterfactual: remove hot names from universe (n1) ===')
key = set(zip(m['date'], m['code']))
mask = np.array([(d,c) in key for d,c in zip(uni['date'], uni['code'])])
rep(uni, 'n1', 'UNIVERSE all n1')
rep(uni[~mask], 'n1', 'UNIVERSE-minus-HOT n1')
rep(uni[mask], 'n1', 'HOT-in-universe n1 (no filter)')
