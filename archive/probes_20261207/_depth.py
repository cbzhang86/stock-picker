
import os, sys, time, sqlite3
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

print('=== kline_cache 深度 ===')
kp = os.path.join(ROOT, 'data', 'cache', 'kline_cache.db')
c = sqlite3.connect(kp)
print('rows', c.execute('select count(*) from kline_cache').fetchone()[0])
print('codes', c.execute('select count(distinct code) from kline_cache').fetchone()[0])
print('days', c.execute('select count(distinct date) from kline_cache').fetchone()[0])
print('range', c.execute('select min(date), max(date) from kline_cache').fetchone())
print('近20日每天只数', c.execute("select date, count(*) from kline_cache where date>='2026-11-10' group by date order by date desc limit 5").fetchall())
print('深度分布(<20/<60/>=60)', c.execute("select sum(case when n<20 then 1 else 0 end), sum(case when n>=20 and n<60 then 1 else 0 end), sum(case when n>=60 then 1 else 0 end) from (select code, count(*) n from kline_cache group by code)").fetchone())
c.close()

print()
print('=== 腾讯行情是否有备用源 ===')
import subprocess
src = open(os.path.join(ROOT, 'core', 'data_engine.py'), encoding='utf-8').read()
for kw in ['qt.gtimg.cn', 'hq.sinajs.cn', 'push2.eastmoney', 'def get_all_quotes']:
    print(' ', kw, '->', src.count(kw))

print()
print('=== sina 分钟线单只抓取耗时（估算全市场成本）===')
import requests
t0 = time.time()
try:
    url = 'https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData'
    r = requests.get(url, params={'symbol':'sh600519','scale':5,'ma':'no','datalen':48}, timeout=10)
    js = r.json()
    print('sina 5m elapsed %.2fs bars=%d' % (time.time()-t0, len(js) if js else 0))
    if js: print('  sample', js[-1])
except Exception as e:
    print('sina ERR', type(e).__name__, str(e)[:150])

print()
print('=== 全市场 5m 日增存储估算 ===')
n_codes = 5200
n_bars = 48  # 5m bars per day
row_bytes = 60
per_day = n_codes * n_bars * row_bytes
print('每日 %d 只 × %d 根 × %dB = %.1f MB/日' % (n_codes, n_bars, row_bytes, per_day/1048576))
print('一年 242 交易日 = %.1f GB' % (per_day*242/1073741824))
print('若只存热榜池(日均80只) = %.2f MB/日, 一年 %.1f GB' % (80*n_bars*row_bytes/1048576, 80*n_bars*row_bytes*242/1073741824))
