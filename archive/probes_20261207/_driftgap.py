import os, sqlite3, sys, json
ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
sys.path.insert(0, ROOT)
from feedback.drift_sample import _t1_returns
FDB = os.path.join(ROOT, 'data/cache/factor_daily.db')
KDB = os.path.join(ROOT, 'data/cache/kline_cache.db')
c = sqlite3.connect(FDB)
have = [r[0] for r in c.execute('SELECT date FROM drift_daily_sample ORDER BY date').fetchall()]
print('drift_daily_sample rows:', len(have), 'first', have[0], 'last', have[-1])
print('recent 15:', have[-15:])
miss = [r[0] for r in c.execute('SELECT DISTINCT date FROM candidate_daily WHERE date NOT IN (SELECT date FROM drift_daily_sample) ORDER BY date DESC LIMIT 40').fetchall()]
print('missing dates (desc,<=40):', len(miss), miss[:20])
for d in miss[:12]:
    codes = [r[0] for r in c.execute('SELECT code FROM candidate_daily WHERE date=? ORDER BY rank', (d,)).fetchall()]
    rets = _t1_returns([(d, x) for x in codes], kline_db=KDB)
    print('  ', d, 'cands', len(codes), 't1_computable', len(rets))
c.close()
