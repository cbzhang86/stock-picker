
import os, sys, json, time, requests
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
URL = "http://zx.10jqka.com.cn/event/api/getharden/date/{date}/orderby/date/orderway/desc/charset/GBK/"
H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36",
     "Referer": "http://zx.10jqka.com.cn/"}
for d in ('2026-12-08', '2026-12-07', '2026-12-04'):
    t0 = time.time()
    try:
        r = requests.get(URL.format(date=d), headers=H, timeout=12)
        js = r.json()
        if isinstance(js, list):
            print(d, 'elapsed %.1fs' % (time.time()-t0), 'LIST len', len(js))
            if js: print('   keys:', list(js[0].keys())[:12], '| sample:', {k: js[0][k] for k in list(js[0].keys())[:7]})
        else:
            data = js.get('data')
            rows = data.get('info') if isinstance(data, dict) else data
            print(d, 'elapsed %.1fs' % (time.time()-t0), 'dict status', js.get('status_code'), 'rows', len(rows or []))
            if rows: print('   keys:', list(rows[0].keys())[:12])
    except Exception as e:
        print(d, 'ERR', type(e).__name__, str(e)[:150])
