import os, sys, sqlite3
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, ROOT); os.chdir(ROOT)
for db in ('data/cache/v5_kline_factor_cache.db',):
    conn = sqlite3.connect(db); c = conn.cursor()
    print('min/max retrieved_at', c.execute('SELECT MIN(retrieved_at), MAX(retrieved_at) FROM kline_snapshots_v5').fetchone())
    print('distinct required_date', c.execute('SELECT COUNT(DISTINCT required_date) FROM kline_snapshots_v5').fetchone())
    print('by required_date', c.execute('SELECT required_date, COUNT(*), MIN(retrieved_at) FROM kline_snapshots_v5 GROUP BY required_date ORDER BY required_date').fetchall())
    conn.close()
