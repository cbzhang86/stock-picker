import os, re, sqlite3, glob, json
ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
K = os.path.join(ROOT, 'data/cache/kline_cache.db')
kc = sqlite3.connect(K)
days = [r[0] for r in kc.execute("SELECT DISTINCT date FROM kline_cache WHERE date>='2026-10-20' ORDER BY date").fetchall()]
kc.close()
briefs = {}
for p in glob.glob(os.path.join(ROOT, 'data/reports', 'short_*_briefing.md')):
    m = re.search(r'short_(\d{8})', os.path.basename(p))
    if m:
        briefs.setdefault(m.group(1), []).append(os.path.basename(p))
n0 = 0
for d in days:
    key = d.replace('-', '')
    b = briefs.get(key, [])
    if not b:
        n0 += 1
    print(key, len(b), (b[:2] if b else 'NONE'))
print('trading days', len(days), 'without briefing:', n0)
for f in ('v5_scheduler_daemon.json', 'kline_daily_update.json'):
    p = os.path.join(ROOT, 'data/run_state', f)
    if os.path.exists(p):
        print('==', f, json.dumps(json.load(open(p, encoding='utf-8')), ensure_ascii=False)[:400])
