import os, sqlite3
ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
FDB = os.path.join(ROOT, 'data/cache/factor_daily.db')
c = sqlite3.connect(FDB)
for t in ('candidate_daily','factor_raw','drift_daily_sample'):
    try:
        rows = c.execute('SELECT date, COUNT(*) FROM %s GROUP BY date ORDER BY date' % t).fetchall()
    except Exception as e:
        print(t, 'ERR', e); continue
    print('==', t, 'days', len(rows), 'rows', sum(r[1] for r in rows))
    print('   first', rows[0], 'last', rows[-1])
    print('   last 12:', rows[-12:])
c.close()
