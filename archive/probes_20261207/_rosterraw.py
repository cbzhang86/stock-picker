import time, os, sys
ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
sys.path.insert(0, ROOT)
t0 = time.time()
import akshare as ak
try:
    df = ak.stock_info_a_code_name()
    print('rows', len(df), 'cols', list(df.columns), 'elapsed', round(time.time() - t0, 1))
    codes = [str(c).zfill(6) for c in df['code']]
    print('unique', len(set(codes)), 'dup', len(codes) - len(set(codes)))
    if len(codes) != len(set(codes)):
        from collections import Counter
        print('dups', Counter(codes).most_common(5))
    names = [str(r.get('code_name') or r.get('name') or '').strip() for r in df.to_dict('records')]
    print('empty names', sum(1 for n in names if not n))
except Exception as exc:
    print('ERR', type(exc).__name__, str(exc)[:200], 'elapsed', round(time.time() - t0, 1))
