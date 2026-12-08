import sqlite3, os
db = os.path.join('data','cache','minute_history_v5.db')
c = sqlite3.connect('file:'+db+'?mode=ro', uri=True)
print('snapshots', c.execute('SELECT COUNT(*), COUNT(DISTINCT code), MIN(retrieved_at), MAX(retrieved_at) FROM minute_snapshots_v5').fetchall())
print('bars', c.execute('SELECT COUNT(*), MIN(market_time), MAX(market_time) FROM minute_bars_v5').fetchall())
print('by source', c.execute('SELECT source, COUNT(*) FROM minute_snapshots_v5 GROUP BY source').fetchall())
print('freq', c.execute('SELECT frequency, COUNT(*) FROM minute_snapshots_v5 GROUP BY frequency').fetchall())
print('sample day', c.execute("SELECT market_time, open, close, volume, amount FROM minute_bars_v5 WHERE market_time LIKE '2026-12-08%' ORDER BY market_time DESC LIMIT 4").fetchall())