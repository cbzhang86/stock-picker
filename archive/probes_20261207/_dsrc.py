# -*- coding: utf-8 -*-
"""数据源体检：每个库/表的行数、最大日期、体积、最后修改。只读，不修改任何东西。"""
import os, sqlite3, json, datetime

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
CACHE = os.path.join(ROOT, 'data', 'cache')

def q(path, sql):
    try:
        uri = 'file:' + path.replace(chr(92), '/') + '?mode=ro'
        c = sqlite3.connect(uri, uri=True, timeout=5)
        r = c.execute(sql).fetchall()
        c.close()
        return r
    except Exception as e:
        return [('ERR', str(e)[:70])]

def tables(path):
    return [r[0] for r in q(path, "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]

print('=== data/cache 库一览 ===')
for f in sorted(os.listdir(CACHE)):
    if not f.endswith('.db'):
        continue
    p = os.path.join(CACHE, f)
    size = os.path.getsize(p) / 1048576.0
    mt = datetime.datetime.fromtimestamp(os.path.getmtime(p)).strftime('%Y-%m-%d %H:%M')
    ts = tables(p)
    print('%-30s %8.1fMB  mtime %s  tables=%d' % (f, size, mt, len(ts)))

print('')
print('=== 关键表行数与最大日期 ===')
KEY = [
    ('kline_cache.db', 'kline_cache', 'date'),
    ('factor_daily.db', 'candidate_daily', 'date'),
    ('factor_daily.db', 'valuation_snapshot', 'date'),
    ('factor_daily.db', 'hot_stocks', 'date'),
    ('factor_daily.db', 'dragon_tiger', 'date'),
    ('factor_daily.db', 'drift_daily_sample', 'date'),
    ('v5_kline_factor_cache.db', 'kline_snapshots_v5', 'required_date'),
    ('v5_kline_factor_cache.db', 'kline_bars_v5', 'date'),
    ('universe_v5.db', 'universe_snapshot_v5', 'observed_at'),
    ('intraday_quotes_v5.db', 'intraday_snapshots_v5', 'received_at'),
    ('minute_history_v5.db', 'minute_bars_v5', 'market_time'),
    ('backtest_cache.db', 'backtest_trades', 'entry_date'),
]
for db, tbl, col in KEY:
    p = os.path.join(CACHE, db)
    if not os.path.exists(p):
        print('%-28s %-24s MISSING' % (db, tbl))
        continue
    cnt = q(p, 'SELECT COUNT(*) FROM ' + tbl)
    mx = q(p, 'SELECT MAX(' + col + ') FROM ' + tbl)
    print('%-28s %-24s rows=%-9s max(%s)=%s' % (db, tbl, cnt[0][0], col, mx[0][0]))

print('')
print('=== 其余库的表清单 ===')
for db in ('kline_verified_v5.db', 'tail_shadow_v5.db', 'eastmoney_prefetch.db', 'asharehub_prefetch.db', 'tdx_fundamentals.db', 'factor_daily.db'):
    p = os.path.join(CACHE, db)
    if os.path.exists(p):
        print('%-28s %s' % (db, ','.join(tables(p))[:140]))

print('')
print('=== predictions / outcomes ===')
DB = os.path.join(ROOT, 'data', 'db')
for f in ('predictions.db',):
    p = os.path.join(DB, f)
    if not os.path.exists(p):
        print(f, 'MISSING')
        continue
    print('---', f, '%.1fMB' % (os.path.getsize(p) / 1048576.0))
    for t in tables(p):
        c = q(p, 'SELECT COUNT(*) FROM ' + t)[0][0]
        cols = [r[1] for r in q(p, 'PRAGMA table_info(' + t + ')')]
        print('   %-24s rows=%-8s cols=%s' % (t, c, ','.join(cols)[:90]))

print('')
print('=== 缓存 json ===')
for f in ('codes_cache.json', 'asharehub_quota.json'):
    p = os.path.join(CACHE, f)
    if os.path.exists(p):
        try:
            d = json.load(open(p, encoding='utf-8'))
            if f == 'codes_cache.json':
                print(f, 'date=', d.get('date'), 'count=', d.get('count'), 'observed_at=', d.get('observed_at'), 'source=', d.get('source'))
            else:
                print(f, json.dumps(d, ensure_ascii=False)[:300])
        except Exception as e:
            print(f, 'ERR', e)