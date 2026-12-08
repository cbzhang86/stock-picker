import sqlite3, os
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
db = os.path.join(ROOT, 'data/cache/v5_kline_cache.db')
conn = sqlite3.connect(db)
c = conn.cursor()
c.execute("SELECT name FROM sqlite_master WHERE type='table'");
print('tables', [r[0] for r in c.fetchall()])
c.execute('SELECT source, amount_unit, COUNT(*) FROM kline_snapshots_v5 GROUP BY source, amount_unit');
print('src/unit', c.fetchall())
c.execute('SELECT MAX(retrieved_at), MAX(required_date) FROM kline_snapshots_v5');
print('max', c.fetchone())
c.execute("SELECT source, COUNT(*) FROM kline_snapshots_v5 WHERE required_date>='2026-11-01' GROUP BY source");
print('recent src', c.fetchall())
c.execute("SELECT required_date, COUNT(*) FROM kline_snapshots_v5 WHERE required_date>='2026-11-25' GROUP BY required_date ORDER BY required_date");
print('recent days', c.fetchall())
conn.close()
