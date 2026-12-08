import os, sys, time
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, ROOT)
from core.data_engine import DataEngine
from scripts.prewarm_v5_kline import fetch_current_roster
eng = DataEngine(initialize_legacy=False)
for i in (1, 2):
    t0 = time.time()
    try:
        r = fetch_current_roster(eng)
        print(i, 'OK roster', len(r), 'elapsed', round(time.time()-t0, 1), flush=True)
    except Exception as e:
        print(i, 'FAIL', type(e).__name__, str(e)[:300], 'elapsed', round(time.time()-t0, 1), flush=True)
