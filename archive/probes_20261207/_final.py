
import os, sys, json, requests
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
URL = "http://zx.10jqka.com.cn/event/api/getharden/date/{date}/orderby/date/orderway/desc/charset/GBK/"
H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36",
     "Referer": "http://zx.10jqka.com.cn/"}
def get(d):
    js = requests.get(URL.format(date=d), headers=H, timeout=12).json()
    data = js.get('data')
    return data.get('info') if isinstance(data, dict) else data
a = {r['code'] for r in get('2026-12-08')}
b = {r['code'] for r in get('2026-12-07')}
print('12-08 请求 vs 12-07 请求 代码集合完全相同:', a == b, '| len', len(a), len(b))
print('12-07 榜单前 3:', [(r['code'], r['name'], r['zhangfu']) for r in get('2026-12-07')[:3]])

print()
print('=== asharehub 配额 vs 候选数量 ===')
q = json.load(open(os.path.join(ROOT, 'data', 'cache', 'asharehub_quota.json'), encoding='utf-8'))
print('今日配额账本:', q)
from core.data_engine import DataEngine
e = DataEngine(initialize_legacy=False)
print('ASHAREHUB_RESERVE =', getattr(e, 'ASHAREHUB_RESERVE', None), '| budget =', e._asharehub_budget)
