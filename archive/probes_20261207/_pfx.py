
import sqlite3, os
root = r'C:\Users\Administrator\Documents\stock-picker-v2\data'
c = sqlite3.connect(os.path.join(root, 'cache', 'kline_cache.db'))
for p in ('302', '689', '920', '605', '688'):
    rows = c.execute("SELECT COUNT(DISTINCT code) FROM kline_cache WHERE code LIKE ?", (p + '%',)).fetchone()[0]
    sample = [r[0] for r in c.execute("SELECT DISTINCT code FROM kline_cache WHERE code LIKE ? LIMIT 5", (p + '%',))]
    print(p, rows, sample)
# 302132 最后交易日
print('302132 last', c.execute("SELECT MAX(date) FROM kline_cache WHERE code='302132'").fetchone())
print('689009 last', c.execute("SELECT MAX(date) FROM kline_cache WHERE code='689009'").fetchone())
