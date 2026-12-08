import os, sys
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, ROOT)
import sqlite3
from datetime import date, datetime
from core.trading_calendar import last_trading_day_readonly

def req(d):
    # 复刻 DataEngine._required_kline_date：14:46 时 requested 退一天，再取最近交易日
    r = d
    if r == d and 0:
        pass
    return last_trading_day_readonly(date.fromisoformat(d) )

db = os.path.join(ROOT, 'data', 'cache', 'v5_kline_factor_cache.db')
con = sqlite3.connect(db)
buckets = dict(con.execute('SELECT required_date, COUNT(*) FROM kline_snapshots_v5 GROUP BY required_date').fetchall()) if con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='kline_snapshots_v5'").fetchone() else {}
if not buckets:
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    print('tables', tables)
print('buckets', sorted(buckets.items()))
for d in ['2026-12-07','2026-12-08','2026-12-09','2026-12-10']:
    today = date.fromisoformat(d)
    prev = last_trading_day_readonly(today - __import__('datetime').timedelta(days=1))
    print(d, '-> required', prev.isoformat(), 'in_db' if prev.isoformat() in buckets else 'MISSING')
