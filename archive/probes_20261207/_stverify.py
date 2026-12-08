
import os, sys, sqlite3, requests, collections
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

# 1) 腾讯行情里的名字（与 akshare 独立）
codes = ['000488', '000056', '301117', '601718', '600080', '000615']
q = ','.join(('sh' if c[0] in '6' else 'sz') + c for c in codes)
r = requests.get('http://qt.gtimg.cn/q=' + q, timeout=10)
r.encoding = 'gbk'
print('=== 腾讯行情返回的名字（独立于 akshare）===')
for line in r.text.strip().split('\n'):
    if '~' in line:
        f = line.split('"')[1].split('~')
        print('  ', f[0], f[1], '价', f[3], '涨幅', f[32] if len(f) > 32 else '?')

# 2) 12-04 盘中快照里有没有 ST 名字（判断历史上股票池是否含 ST）
c = sqlite3.connect(os.path.join(ROOT, 'data', 'cache', 'intraday_quotes_v5.db'))
rows = c.execute("select distinct code, name from intraday_quotes_v5 where received_at like '2026-12-04%'").fetchall()
st = [(a, b) for a, b in rows if 'ST' in (b or '').upper() or '退' in (b or '')]
print()
print('=== 12-04 盘中快照 %d 只里，名字带 ST/退 的 %d 只 ===' % (len(rows), len(st)))
print('  样本:', st[:6])
c.close()

# 3) 同花顺榜单今天（盘中 09:27）是否已出当日数据
URL = "http://zx.10jqka.com.cn/event/api/getharden/date/{date}/orderby/date/orderway/desc/charset/GBK/"
H = {"User-Agent": "Mozilla/5.0", "Referer": "http://zx.10jqka.com.cn/"}
js = requests.get(URL.format(date='2026-12-08'), headers=H, timeout=12).json()
data = js.get('data')
rows = data.get('info') if isinstance(data, dict) else data
print()
print('=== 09:27 盘中请求 12-08 榜单：%d 行，date 字段分布 %s ===' % (
    len(rows or []), dict(collections.Counter(r.get('date') for r in (rows or [])))))
