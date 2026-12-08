
import os, sys, json, time, requests
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
URL = "http://zx.10jqka.com.cn/event/api/getharden/date/{date}/orderby/date/orderway/desc/charset/GBK/"
H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36",
     "Referer": "http://zx.10jqka.com.cn/"}
for d in ('2026-12-08', '2026-12-07'):
    t0 = time.time()
    try:
        r = requests.get(URL.format(date=d), headers=H, timeout=12)
        js = r.json()
        rows = (js.get('data') or {}).get('info') or js.get('data') or []
        if isinstance(rows, dict): rows = rows.get('info', [])
        print(d, 'elapsed %.1fs' % (time.time()-t0), 'status', js.get('status_code'), 'rows', len(rows))
        if rows:
            print('   sample keys:', list(rows[0].keys())[:12])
            print('   first:', {k: rows[0].get(k) for k in list(rows[0].keys())[:8]})
    except Exception as e:
        print(d, 'ERR', type(e).__name__, str(e)[:120])

print()
print('=== 定时任务是否落 实时快照（V5_SCHEDULER_RUN_ID 来源）===')
import subprocess
g = subprocess.run(['git','grep','-n','V5_SCHEDULER_RUN_ID','--','*.py'], capture_output=True, text=True, encoding='utf-8', cwd=ROOT)
print(g.stdout[:1500])
