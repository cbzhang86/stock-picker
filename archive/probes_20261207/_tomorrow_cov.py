import os, sys, random, sqlite3
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, ROOT); os.chdir(ROOT)
from datetime import datetime
import core.trading_calendar as tc
from core.data_engine import DataEngine
from core.data_quality_monitor import DataQualityMonitor
tc.beijing_now = lambda: datetime(2026, 12, 8, 14, 46, 0)
conn = sqlite3.connect('data/cache/kline_cache.db')
codes = [r[0] for r in conn.execute("SELECT DISTINCT code FROM kline_cache WHERE date='2026-12-07'").fetchall()]
conn.close()
random.seed(7); sample = random.sample(codes, 300)
de = DataEngine(initialize_legacy=False)
stocks = []
miss = []
for code in sample:
    kl = de.get_kline(code, require_provenance=True, cache_only=True)
    if kl is None or kl.empty:
        miss.append(code); continue
    stocks.append({'code': code, 'kline_df': kl})
print('sample', len(sample), 'loaded', len(stocks), 'missing', len(miss))
print('kline_reason(first5)', DataQualityMonitor.recommendation_kline_reason(stocks[:5], datetime(2026,12,7).date(), datetime(2026,12,8,14,46)))
print('amount_reason', DataQualityMonitor.amount_factor_coverage_reason(stocks))
bad = [s['code'] for s in stocks if DataQualityMonitor.amount_factor_coverage_reason([s]) is not None]
print('amount-invalid', len(bad), bad[:10])
