
import requests, collections
URL = "http://zx.10jqka.com.cn/event/api/getharden/date/{date}/orderby/date/orderway/desc/charset/GBK/"
H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36",
     "Referer": "http://zx.10jqka.com.cn/"}
for d in ('2026-12-08', '2026-12-07'):
    js = requests.get(URL.format(date=d), headers=H, timeout=12).json()
    data = js.get('data')
    rows = data.get('info') if isinstance(data, dict) else data
    dates = collections.Counter(r.get('date') for r in rows)
    print(d, '-> request date', d, '| rows', len(rows), '| 返回行的 date 字段分布:', dict(dates))
    if rows:
        r0 = rows[0]
        print('   ', r0.get('name'), r0.get('code'), '涨幅', r0.get('zhangfu'), '收盘价', r0.get('close'), 'date', r0.get('date'))
    # 也看 data 层其它字段
    if isinstance(data, dict):
        print('   data 其它字段:', {k: v for k, v in data.items() if k != 'info'})
