import sys, os, json, time
sys.path.insert(0, os.getcwd())
import requests
UA = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://finance.sina.com.cn'}
t0 = time.time()
r = requests.get('https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData',
                 params={'symbol': 'sh600519', 'scale': '5', 'ma': 'no', 'datalen': '48'}, headers=UA, timeout=10)
print('status', r.status_code, 'elapsed', round(time.time()-t0, 2), 'bytes', len(r.content))
rows = json.loads(r.text)
print('rows', len(rows))
print('cols', list(rows[0].keys()))
print('first', rows[0])
print('last', rows[-1])
nz = sum(1 for x in rows if float(x.get('amount') or 0) > 0)
print('amount>0', nz, '/', len(rows))