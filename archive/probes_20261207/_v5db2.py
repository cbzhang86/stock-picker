import os, sys, sqlite3
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, ROOT); os.chdir(ROOT)
from core.data_engine import DataEngine
de = DataEngine(initialize_legacy=False)
print('data_engine v5 path =', getattr(de, '_v5_kline_cache_path', 'MISSING'))
for db in ('data/cache/v5_kline_cache.db', 'data/cache/v5_kline_factor_cache.db'):
    if not os.path.exists(db):
        print(db, 'NOT FOUND'); continue
    conn = sqlite3.connect(db); c = conn.cursor()
    c.execute("SELECT name FROM sqlite_master WHERE type='table'");
    tabs = [r[0] for r in c.fetchall()]
    print(db, round(os.path.getsize(db)/1048576, 1), 'MB tables', tabs)
    if 'kline_snapshots_v5' in tabs:
        print('  req dates', c.execute('SELECT required_date, COUNT(*) FROM kline_snapshots_v5 GROUP BY required_date ORDER BY required_date').fetchall()[-8:])
        print('  src', c.execute('SELECT source, amount_unit, COUNT(*) FROM kline_snapshots_v5 GROUP BY source, amount_unit').fetchall())
    conn.close()
import scripts.prewarm_v5_kline as pk
print('prewarm V5_KLINE_DB =', getattr(pk, 'V5_FACTOR_DB', None) or [n for n in dir(pk) if 'DB' in n or 'CACHE' in n])
