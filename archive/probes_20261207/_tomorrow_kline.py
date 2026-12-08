import os, sys, sqlite3
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, ROOT); os.chdir(ROOT)
db = 'data/cache/v5_kline_cache.db'
conn = sqlite3.connect(db)
print('required_date dist', conn.execute('SELECT required_date, COUNT(*) FROM kline_snapshots_v5 GROUP BY required_date ORDER BY required_date').fetchall())
print('distinct codes', conn.execute('SELECT COUNT(DISTINCT code) FROM kline_snapshots_v5').fetchone())
conn.close()
import core.trading_calendar as tc
from datetime import datetime
from core.data_engine import DataEngine
real_now = tc.beijing_now
fake = datetime(2026, 12, 8, 14, 46, 0)
tc.beijing_now = lambda: fake
de = DataEngine(initialize_legacy=False)
print('required for 12-08 14:46 ->', de._required_kline_date('2026-12-08'))
kl = de.get_kline('600519', require_provenance=True, cache_only=True)
print('600519 rows', 0 if kl is None else len(kl), None if kl is None or not len(kl) else str(kl['date'].max())[:10])
kl2 = de.get_kline('000001', require_provenance=True, cache_only=True)
print('000001 rows', 0 if kl2 is None else len(kl2))
tc.beijing_now = real_now
