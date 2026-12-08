
import sys, os
sys.path.insert(0, r'C:\Users\Administrator\Documents\stock-picker-v2')
from core.data_engine import DataEngine
e = DataEngine(initialize_legacy=False)
df = e.get_all_quotes()
n = len(df)
for col in ('pe', 'pb', 'total_market_cap', 'turnover', 'volume_ratio', 'pct_chg'):
    if col in df.columns:
        nn = df[col].notna().sum()
        print('%-18s 非空 %5d / %d  (%.1f%%)' % (col, nn, n, nn * 100.0 / n))
print('rows', n)
print('pe>0 且 pb>0:', int(((df['pe'] > 0) & (df['pb'] > 0)).sum()))
# 302132 / 689009 是否在库里、是否有行情
for c in ('302132', '689009'):
    row = df[df['code'] == c]
    print(c, 'in quotes:', len(row), (row['name'].iloc[0] if len(row) else ''), (row['price'].iloc[0] if len(row) else ''))
