
import os, sys, sqlite3
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
c = sqlite3.connect(os.path.join(ROOT, 'data', 'cache', 'universe_v5.db'))
rows = c.execute("""select s.observed_at, c.code from universe_snapshot_v5 s
                    join universe_codes_v5 c on c.id = s.id
                    where s.observed_at like '2026-12-0%' or s.observed_at like '2026-12-08%'""").fetchall()
from collections import defaultdict
buckets = defaultdict(set)
for at, code in rows:
    buckets[at[:10]].add(code)
c.close()
for d in sorted(buckets):
    print(d, len(buckets[d]))
old = buckets.get('2026-12-05', set())
new = buckets.get('2026-12-08', set())
print('\n12-05 ->12-08 新增 %d 只, 消失 %d 只' % (len(new-old), len(old-new)))
print('消失样本:', sorted(old-new)[:20])
print('新增样本:', sorted(new-old)[:20])

print()
print('=== 直接问 akshare 现在的名册规模 ===')
import akshare as ak, time
t0 = time.time()
df = ak.stock_info_a_code_name()
print('rows=%d elapsed=%.1fs cols=%s' % (len(df), time.time()-t0, list(df.columns)))
codes = set(df['code'].astype(str).str.zfill(6))
print('原始 6 位代码数:', len(codes))
print('与 12-05 快照交集:', len(codes & old), '| 12-05 有但现在没在原始名册里的:', len(old - codes))
print('现在名册有但 12-05 快照没有的:', len(codes - old))
