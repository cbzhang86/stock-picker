
import os, sys, sqlite3, json
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
p = os.path.join(ROOT, 'data', 'cache', 'minute_history_v5.db')
c = sqlite3.connect(p)
for t in ('minute_snapshots_v5', 'minute_bars_v5'):
    cols = c.execute('PRAGMA table_info(%s)' % t).fetchall()
    print(t, [x[1] for x in cols])
    print('  rows:', c.execute('select count(*) from %s' % t).fetchone()[0])
print('sample snapshot:', c.execute('select * from minute_snapshots_v5 limit 2').fetchall())
print('sample bar:', c.execute('select * from minute_bars_v5 limit 2').fetchall())
print('db bytes:', os.path.getsize(p))
bars = c.execute('select count(*) from minute_bars_v5').fetchone()[0]
snap = c.execute('select count(*) from minute_snapshots_v5').fetchone()[0]
print('bytes/bar = %.1f  bytes/snapshot = %.1f' % (os.path.getsize(p)/max(bars,1), os.path.getsize(p)/max(snap,1)))
c.close()

fp = os.path.join(ROOT, 'data', 'cache', 'factor_daily.db')
fc = sqlite3.connect(fp)
n = fc.execute('select count(distinct date) from hot_stocks').fetchone()[0]
tot = fc.execute('select count(*) from hot_stocks').fetchone()[0]
print('\nhot_stocks days=%d rows=%d avg/day=%.1f' % (n, tot, tot/n))
print('单日最多:', fc.execute('select date, count(*) c from hot_stocks group by date order by c desc limit 3').fetchall())
print('单日最少:', fc.execute('select date, count(*) c from hot_stocks group by date order by c asc limit 3').fetchall())
fc.close()
