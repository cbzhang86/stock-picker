import os, sqlite3
ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
P = os.path.join(ROOT, 'data/db/predictions.db')
F = os.path.join(ROOT, 'data/cache/factor_daily.db')
K = os.path.join(ROOT, 'data/cache/kline_cache.db')
kc = sqlite3.connect(K)
days = [r[0] for r in kc.execute("SELECT DISTINCT date FROM kline_cache WHERE date>='2026-10-20' ORDER BY date").fetchall()]
kc.close()
pc = sqlite3.connect(P)
pred = dict(pc.execute("SELECT date, COUNT(*) FROM predictions WHERE date>='2026-10-20' GROUP BY date").fetchall())
pc.close()
fc = sqlite3.connect(F)
raw = dict(fc.execute("SELECT date, COUNT(*) FROM factor_raw WHERE date>='2026-10-20' GROUP BY date").fetchall())
cand = dict(fc.execute("SELECT date, COUNT(*) FROM candidate_daily WHERE date>='2026-10-20' GROUP BY date").fetchall())
fc.close()
print('date        pred  raw  cand')
missing = 0
for d in days:
    p = pred.get(d, 0); r = raw.get(d, 0); c = cand.get(d, 0)
    if p == 0:
        missing += 1
    print('%s  %4d %4d %4d%s' % (d, p, r, c, '   <-- NO pred' if p == 0 else ''))
print('kline days', len(days), 'days without predictions:', missing)
