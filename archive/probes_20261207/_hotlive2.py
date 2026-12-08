
import os, sys, time
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from core.data_engine import DataEngine
eng = DataEngine(initialize_legacy=False)
t0 = time.time()
df = eng.get_ths_hot_stocks()
print('elapsed %.2fs shape=%s' % (time.time()-t0, getattr(df, 'shape', None)))
if df is not None and len(df):
    print('columns:', list(df.columns))
    print(df.head(6).to_string()[:2000])
    print('source status:', eng.get_data_source_summary().get('ths_hot'))
