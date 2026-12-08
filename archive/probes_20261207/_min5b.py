import sys, os, json, time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, os.getcwd())
import requests
UA = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://finance.sina.com.cn'}
def bars(sym):
    r = requests.get('https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData',
                     params={'symbol': sym, 'scale': '5', 'ma': 'no', 'datalen': '48'}, headers=UA, timeout=12)
    return json.loads(r.text)
now = datetime.now()
rows = bars('sh600519')
print('now', now.isoformat(), 'last_bar', rows[-1]['day'], 'future', rows[-1]['day'] > now.isoformat())
n_future = sum(1 for x in rows if x['day'] > now.isoformat())
print('future bars', n_future)
codes = ['sh600519','sz000001','sh601318','sz300750','sh600036','sz002594','sh600030','sz000858','sh601899','sz000063','sh600276','sz002415','sh600887','sz300059','sh601012','sz000725','sh600585','sz002304','sh601166','sz000333']
t0 = time.time()
with ThreadPoolExecutor(max_workers=8) as ex:
    res = list(ex.map(bars, codes))
el = time.time()-t0
print('codes', len(codes), 'elapsed', round(el,2), 'per_code', round(el/len(codes),3), 'rows', [len(x) for x in res][:5])
print('est 200 codes @8w', round(el/len(codes)*200,1), 's')