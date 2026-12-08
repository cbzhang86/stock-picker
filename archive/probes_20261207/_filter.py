
import os, sys
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
import akshare as ak
from core.data_engine import DataEngine
e = DataEngine(initialize_legacy=False)
df = ak.stock_info_a_code_name()
rows = df.to_dict('records')
kept, st, delist, other = [], [], [], []
for r in rows:
    code = str(r.get('code') or '').strip().zfill(6)
    name = str(r.get('name') or '').strip()
    if not (code.startswith(e.SH_PREFIXES) or code.startswith(e.SZ_PREFIXES)):
        other.append((code, name)); continue
    if 'ST' in name.upper() or '退' in name:
        st.append((code, name)); continue
    kept.append(code)
print('原始 %d | 前缀合格保留 %d | 前缀外 %d | ST/退市 %d' % (len(rows), len(kept), len(other), len(st)))
print('前缀外样本:', other[:8])
print('ST 样本:', st[:8])
