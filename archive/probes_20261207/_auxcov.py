
import os, sqlite3, json
ROOT = r'C:\Users\Administrator\Documents\stock-picker-v2'
C = os.path.join(ROOT, 'data', 'cache')

def show(db, table, codecol='code', datecol='date'):
    p = os.path.join(C, db)
    if not os.path.exists(p):
        print('%-28s %-22s MISSING' % (db, table)); return
    c = sqlite3.connect(p)
    cols = [r[1] for r in c.execute('PRAGMA table_info(%s)' % table)]
    n = c.execute('select count(*) from %s' % table).fetchone()[0]
    parts = ['rows=%d' % n]
    if codecol in cols:
        parts.append('codes=%d' % c.execute('select count(distinct %s) from %s' % (codecol, table)).fetchone()[0])
    if datecol in cols:
        try:
            parts.append('range=%s~%s' % c.execute('select min(%s),max(%s) from %s' % (datecol, datecol, table)).fetchone())
        except Exception:
            pass
    print('%-28s %-22s %s' % (db, table, ' '.join(parts)))

show('asharehub_prefetch.db', 'tech_factors')
show('asharehub_prefetch.db', 'concepts')
show('asharehub_prefetch.db', 'financial')
show('eastmoney_prefetch.db', 'blocks')
show('eastmoney_prefetch.db', 'dragon_tiger')
show('tdx_fundamentals.db', 'fundamentals')
show('events.db', 'events')
show('factor_daily.db', 'valuation_snapshot')
show('factor_daily.db', 'capital_flow')
show('factor_daily.db', 'north_flow')
show('factor_daily.db', 'factor_raw')
show('factor_daily.db', 'dragon_tiger')
show('factor_daily.db', 'drift_daily_sample')

print()
print('=== 关键：long_term 权重 fundamental 0.40 的数据底座 ===')
c = sqlite3.connect(os.path.join(C, 'tdx_fundamentals.db'))
print('tdx fundamentals 样本:', c.execute('select * from fundamentals limit 5').fetchall())
c2 = sqlite3.connect(os.path.join(C, 'asharehub_prefetch.db'))
print('asharehub financial 列:', [r[1] for r in c2.execute('PRAGMA table_info(financial)')])
print('asharehub financial 样本:', c2.execute('select * from financial limit 2').fetchall())
