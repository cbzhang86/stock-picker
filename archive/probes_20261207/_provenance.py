import os, sys
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, ROOT); os.chdir(ROOT)
from datetime import datetime
from core.v5_kline_cache import read_snapshot, read_snapshots
from core.trading_calendar import beijing_now
p = 'data/cache/v5_kline_cache.db'
now = beijing_now()
print('now', now.isoformat())
for rd in ('2026-12-04', '2026-12-07'):
    r = read_snapshot(p, '600519', as_of=now, required_date=datetime.strptime(rd, '%Y-%m-%d').date(), start_date='2026-09-01')
    print(rd, 'hit' if r is not None else 'MISS', (None if r is None else len(r)))
from core.data_engine import DataEngine
de = DataEngine(initialize_legacy=False)
kl = de.get_kline('600519', require_provenance=True, cache_only=True)
print('get_kline today ->', None if kl is None else (len(kl), str(kl['date'].max())[:10] if len(kl) else ''))
