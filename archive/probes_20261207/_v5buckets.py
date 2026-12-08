import sqlite3, os
ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
for db in ['data/cache/v5_kline_factor_cache.db', 'data/cache/v5_kline_cache.db']:
    p = os.path.join(ROOT, db)
    con = sqlite3.connect(p)
    cur = con.cursor()
    tabs = [r[0] for r in cur.execute("select name from sqlite_master where type='table'")]
    print('DB', db, 'size', os.path.getsize(p)//1024, 'KB', tabs)
    for t in tabs:
        cols = [c[1] for c in cur.execute(f'PRAGMA table_info({t})')]
        if 'required_date' in cols:
            rows = cur.execute(f"select required_date, count(*), max(retrieved_at) from {t} group by required_date order by required_date").fetchall()
            print('  table', t, 'required_date buckets:', len(rows))
            for r in rows[-12:]:
                print('   ', r)
    con.close()
