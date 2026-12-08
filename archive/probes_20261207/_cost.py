
import os, sys, sqlite3, json
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

print('=== minute_history_v5 存储成本实测 ===')
p = os.path.join(ROOT, 'data', 'cache', 'minute_history_v5.db')
print('db bytes:', os.path.getsize(p))
c = sqlite3.connect(p)
rows = c.execute('select count(*) from minute_bars_v5').fetchone()[0]
codes = c.execute('select count(distinct code) from minute_bars_v5').fetchone()[0]
days = c.execute("select count(distinct substr(market_time,1,10)) from minute_bars_v5").fetchone()[0]
print(f'bars rows={rows} codes={codes} days={days}')
r = c.execute("select code, substr(market_time,1,10) d, count(*) n from minute_bars_v5 group by code, d order by n desc limit 5").fetchall()
print('每 code-day bar 数 top5:', r)
print('库字节/行 =', round(os.path.getsize(p)/max(rows,1), 1))
c.close()

print()
print('=== kline_cache 参照 ===')
kp = os.path.join(ROOT, 'data', 'cache', 'kline_cache.db')
kc = sqlite3.connect(kp)
kr = kc.execute('select count(*) from kline_cache').fetchone()[0]
print('kline rows=%d db=%dMB bytes/row=%.1f' % (kr, os.path.getsize(kp)//1048576, os.path.getsize(kp)/kr))
kc.close()

print()
print('=== 同花顺强势股实时接口现状（决定 A1 能否实时取榜）===')
from core.data_engine import DataEngine
eng = DataEngine(initialize_legacy=False)
try:
    import time as _t
    t0 = _t.time()
    df = eng._get_ths_hot_stocks()
    print('elapsed %.2fs shape=%s' % (_t.time()-t0, getattr(df, 'shape', None)))
    if df is not None and len(df):
        print('columns:', list(df.columns))
        print(df.head(3).to_string())
except Exception as e:
    print('ERR', type(e).__name__, str(e)[:200])

print()
print('=== 每日热榜票数量分布 ===')
fp = os.path.join(ROOT, 'data', 'cache', 'factor_daily.db')
fc = sqlite3.connect(fp)
n = fc.execute('select count(distinct date) from hot_stocks').fetchone()[0]
tot = fc.execute('select count(*) from hot_stocks').fetchone()[0]
print('hot_stocks days=%d rows=%d avg/day=%.1f' % (n, tot, tot/n))
d = fc.execute('select date, count(*) c from hot_stocks group by date order by c desc limit 3').fetchall()
print('单日最多:', d)
d2 = fc.execute('select date, count(*) c from hot_stocks group by date order by c asc limit 3').fetchall()
print('单日最少:', d2)
fc.close()
