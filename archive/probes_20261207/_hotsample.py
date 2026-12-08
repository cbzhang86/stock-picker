
import requests, json, collections, time, sys
H = {'User-Agent': 'Mozilla/5.0', 'Referer': 'http://zx.10jqka.com.cn/'}
for i in range(12):
    try:
        js = requests.get('http://zx.10jqka.com.cn/event/api/getharden/date/2026-12-08/orderby/date/orderway/desc/charset/GBK/',
                          headers=H, timeout=12).json()
        d = js.get('data')
        rows = d.get('info') if isinstance(d, dict) else d
        print(time.strftime('%H:%M:%S'), 'rows', len(rows or []),
              dict(collections.Counter(r.get('date') for r in (rows or []))),
              flush=True)
    except Exception as exc:
        print(time.strftime('%H:%M:%S'), 'ERR', str(exc)[:80], flush=True)
    time.sleep(18)
