import requests, json, time
from datetime import datetime
UA = {'User-Agent': 'Mozilla/5.0', 'Referer': 'http://zx.10jqka.com.cn/'}
for d in ('2026-12-08', '2026-12-07'):
    t0 = time.time()
    r = requests.get('http://zx.10jqka.com.cn/event/api/getharden/date/%s/orderby/date/orderway/desc/charset/GBK/' % d, headers=UA, timeout=10)
    r.encoding = 'gbk'
    payload = r.json()
    if isinstance(payload, dict):
        data = payload.get('data') or {}
        rows = data.get('info') if isinstance(data, dict) else data
    else:
        rows = payload
    rows = rows or []
    dates = {}
    for x in rows:
        if isinstance(x, dict):
            dates[x.get('date')] = dates.get(x.get('date'), 0) + 1
    print(d, 'now', datetime.now().strftime('%H:%M:%S'), 'elapsed', round(time.time()-t0,2), 'rows', len(rows), 'date_hist', dates)
    if rows and isinstance(rows[0], dict):
        print('  sample', {k: rows[0].get(k) for k in ('code','name','date','zhangfu','close')})