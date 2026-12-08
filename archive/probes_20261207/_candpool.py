import sqlite3, os
db = os.path.join('data','cache','factor_daily.db')
c = sqlite3.connect('file:'+db+'?mode=ro', uri=True)
print('cols', [r[1] for r in c.execute('PRAGMA table_info(candidate_daily)')])
print('per-day', c.execute('SELECT date, COUNT(*) n, COUNT(DISTINCT code) k FROM candidate_daily GROUP BY date ORDER BY date DESC LIMIT 6').fetchall())
print('hot per-day', c.execute('SELECT date, COUNT(*) FROM hot_stocks GROUP BY date ORDER BY date DESC LIMIT 4').fetchall())