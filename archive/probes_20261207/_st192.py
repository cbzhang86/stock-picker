
import os, sys, sqlite3, collections
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
import akshare as ak
df = ak.stock_info_a_code_name()
name_of = {str(r['code']).zfill(6): str(r.get('name') or '') for r in df.to_dict('records')}

c = sqlite3.connect(os.path.join(ROOT, 'data', 'cache', 'universe_v5.db'))
old = {x[0] for x in c.execute("""select code from universe_codes_v5 where id in
    (select id from universe_snapshot_v5 where observed_at like '2026-12-05%')""")}
c.close()

st = [x for x in old if 'ST' in name_of.get(x, '').upper() or '退' in name_of.get(x, '')]
kind = collections.Counter()
for x in st:
    n = name_of[x]
    kind['*ST' if n.startswith('*ST') else ('ST' if n.startswith('ST') else '其他')] += 1
print('192 只里的前缀分布:', dict(kind))
print('样本名字:', [(x, name_of[x]) for x in st[:6]])

# 这些票最近还在交易吗
kc = sqlite3.connect(os.path.join(ROOT, 'data', 'cache', 'kline_cache.db'))
q = ','.join('?' * len(st))
last = kc.execute('select max(date) from kline_cache where code in (%s)' % q, st).fetchone()[0]
print('这 192 只在 kline_cache 里的最后交易日最大值:', last)
cnt_today = kc.execute('select count(distinct code) from kline_cache where date=? and code in (%s)' % q, ['2026-12-07'] + st).fetchone()[0]
print('它们在 2026-12-07 仍有多少只有日线:', cnt_today, '/', len(st))
kc.close()

# 对照：这些代码在 12-07 的 codes_cache 里算不算“正常票”
import json
cc = json.load(open(os.path.join(ROOT, 'data', 'cache', 'codes_cache.json'), encoding='utf-8'))
print('12-07 codes_cache count =', cc.get('count'), '| 其中现在 ST 的:', len(set(cc.get('codes') or []) & set(st)))
