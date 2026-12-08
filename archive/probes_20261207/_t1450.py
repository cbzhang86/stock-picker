# -*- coding: utf-8 -*-
"""14:50 快照价 vs 当日收盘价：量化「14:46 启动是否太早」。"""
import os, sqlite3, statistics
ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
KS = os.path.join(ROOT, 'data', 'cache', 'kline_cache.db')
IQ = os.path.join(ROOT, 'data', 'cache', 'intraday_quotes_v5.db')

srcs = ['2026-12-04T14:50:34.826472', '2026-12-03T14:50:38.057424', '2026-12-03T10:07:15.364793']
con = sqlite3.connect(IQ)
k = sqlite3.connect(KS)
for snap_at in srcs:
    snap_date = snap_at[:10]
    rows = con.execute("select code, price from intraday_quotes_v5 where received_at=?", (snap_at,)).fetchall()
    close = {}
    for rec in k.execute("select code, close from kline_cache where date=?", (snap_date,)):
        close[str(rec[0]).zfill(6)] = float(rec[1]) if rec[1] else None
    devs = []
    for code, p in rows:
        c = close.get(str(code).zfill(6))
        if c and p and c > 0 and float(p) > 0:
            devs.append((float(p) / c - 1.0) * 100.0)
    print('== snap', snap_at, 'rows', len(rows), 'close rows', len(close), 'paired', len(devs))
    if not devs:
        continue
    devs.sort()
    n = len(devs)
    print('   mean %.4f%%  median %.4f%%  p05 %.4f  p25 %.4f  p75 %.4f  p95 %.4f' % (
        statistics.mean(devs), statistics.median(devs),
        devs[int(n*0.05)], devs[int(n*0.25)], devs[int(n*0.75)], devs[int(n*0.95)]))
    absd = sorted(abs(x) for x in devs)
    print('   abs mean %.4f%%  median %.4f%%  p90 %.4f%%  p99 %.4f%%  max %.4f%%' % (
        statistics.mean(absd), statistics.median(absd), absd[int(n*0.90)], absd[int(n*0.99)], absd[-1]))
    for th in (0.5, 1.0, 2.0, 3.0, 5.0):
        print('   |dev|>%.1f%%: %.2f%%' % (th, 100.0 * sum(1 for x in absd if x > th) / n))
con.close(); k.close()
