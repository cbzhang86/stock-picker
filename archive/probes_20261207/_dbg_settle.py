import sys, os, json, tempfile
sys.path.insert(0, os.getcwd())
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch
import core.trading_calendar as cal
from scripts import prewarm_v5_kline as pk
from tests.test_prewarm_settle import session_strings, short_fetch

real = cal.is_trading_day_readonly
def spy(d=None):
    r = real(d)
    print('CHECK', d, '->', r, file=sys.stderr)
    return r

with tempfile.TemporaryDirectory() as d:
    db = Path(d)/'bars.db'; rc = Path(d)/'r.json'
    with patch('core.trading_calendar.trading_days', return_value=session_strings()), \
         patch('core.trading_calendar.beijing_now', return_value=datetime(2026,11,11,16,0)), \
         patch('core.data_engine.DataEngine', return_value=object()), \
         patch.object(cal, 'is_trading_day_readonly', spy), \
         patch('scripts.prewarm_v5_kline.fetch_baostock_code_history', lambda days,wanted,workers=1: short_fetch(bars=30)(days,wanted)):
        print('RC', pk.main(['--db',str(db),'--receipt',str(rc),'--required-date','2026-11-10','--batch-size','2','--codes','600000,600001']))
        print(rc.read_text(encoding='utf-8')[:400])
