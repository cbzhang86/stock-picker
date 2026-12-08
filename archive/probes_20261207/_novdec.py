import os, sqlite3, glob, collections
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
db = sqlite3.connect(os.path.join(ROOT, 'data/db/predictions.db'))
rows = db.execute("SELECT date, mode, COUNT(*) FROM predictions WHERE date >= '2026-11-01' GROUP BY date, mode ORDER BY date").fetchall()
by = collections.defaultdict(dict)
for d, m, n in rows:
    by[d][m] = n
print('date        short shadow other')
for d in sorted(by):
    x = by[d]
    print(d, str(x.get('short', 0)).rjust(6), str(x.get('shadow', 0)).rjust(6), str({k: v for k, v in x.items() if k not in ('short', 'shadow')} or ''))
briefs = sorted(os.path.basename(p) for p in glob.glob(os.path.join(ROOT, 'data/reports/short_2026*_briefing.md')))
bd = sorted(set(b[6:14] for b in briefs if b[6:14] >= '20261101'))
print('briefing days >= 11-01:', len(bd))
print(bd)
