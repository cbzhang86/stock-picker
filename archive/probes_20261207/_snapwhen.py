import os, sys, sqlite3
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, ROOT); os.chdir(ROOT)
for db in ('data/cache/v5_kline_factor_cache.db', 'data/cache/v5_kline_cache.db'):
    conn = sqlite3.connect(db); c = conn.cursor()
    c.execute('PRAGMA table_info(kline_snapshots_v5)'); print(db, 'cols', [r[1] for r in c.fetchall()])
    try:
        rows = c.execute('SELECT required_date, retrieved_at, COUNT(*) FROM kline_snapshots_v5 GROUP BY required_date, retrieved_at ORDER BY retrieved_at DESC LIMIT 12').fetchall()
    except Exception as e:
        rows = [('ERR', str(e), 0)]
    print(' ', rows)
    conn.close()
