
import os, sys, time
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from core.data_engine import DataEngine
eng = DataEngine(initialize_legacy=False)

print('=== 同花顺强势股接口（A1 形态的成榜来源）===')
t0 = time.time()
try:
    df = eng._get_ths_hot_stocks()
    print('elapsed %.2fs' % (time.time()-t0))
    print('type', type(df), 'shape', getattr(df, 'shape', None))
    if df is not None and len(df):
        print('columns:', list(df.columns))
        print(df.head(5).to_string()[:1500])
except Exception as e:
    print('ERR', type(e).__name__, str(e)[:300])

print()
print('=== 榜单里今天有没有数据（date 字段）===')
try:
    import akshare as ak
    t0 = time.time()
    raw = ak.stock_rank_cxg_ths(symbol='创月新高')
    print('akshare 强势股 elapsed %.1fs shape=%s' % (time.time()-t0, getattr(raw, 'shape', None)))
    if raw is not None and len(raw):
        print('cols', list(raw.columns))
        print(raw.head(3).to_string()[:800])
except Exception as e:
    print('akshare ERR', type(e).__name__, str(e)[:200])
