
import os, sys, sqlite3, collections
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
import akshare as ak
from core.data_engine import DataEngine
e = DataEngine(initialize_legacy=False)
df = ak.stock_info_a_code_name()
rows = df.to_dict('records')
out = collections.Counter()
ex = {}
for r in rows:
    code = str(r.get('code') or '').strip().zfill(6)
    name = str(r.get('name') or '').strip()
    if code.startswith(e.SH_PREFIXES) or code.startswith(e.SZ_PREFIXES):
        continue
    p = code[:3]
    out[p] += 1
    ex.setdefault(p, []).append((code, name))
print('=== 被前缀白名单挡在外面的 %d 只，按前三位分组 ===' % sum(out.values()))
for p, n in out.most_common():
    print('  %s 开头 %3d 只  样本 %s' % (p, n, ex[p][:3]))

# 12-05 快照里现在变成 ST 的有多少
c = sqlite3.connect(os.path.join(ROOT, 'data', 'cache', 'universe_v5.db'))
old = {x[0] for x in c.execute("""select code from universe_codes_v5 where id in
    (select id from universe_snapshot_v5 where observed_at like '2026-12-05%')""")}
c.close()
name_of = {str(r['code']).zfill(6): str(r.get('name') or '') for r in rows}
now_st = [x for x in old if 'ST' in name_of.get(x, '').upper() or '退' in name_of.get(x, '')]
print()
print('=== 12-05 快照 %d 只，今天名字带 ST/退 的 %d 只 ===' % (len(old), len(now_st)))
print('样本:', [(x, name_of.get(x)) for x in now_st[:5]])
missing_name = [x for x in old if x not in name_of]
print('12-05 快照里今天连名字都查不到的:', len(missing_name), missing_name[:5])
