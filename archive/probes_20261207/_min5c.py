import sys, os, json, time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, os.getcwd())
import requests
UA = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://finance.sina.com.cn'}
codes = ['sh600519','sz000001','sh601318','sz300750','sh600036','sz002594','sh600030','sz000858','sh601899','sz000063','sh600276','sz002415','sh600887','sz300059','sh601012','sz000725','sh600585','sz002304','sh601166','sz000333','sh601398','sz000568','sh600009','sz002027','sh601888','sz300760','sh603259','sz002714','sh600436','sz000651','sh601668','sz002812','sh600028','sz300124','sh601088','sz002466','sh600309','sz300015','sh601857','sz000538']
def bars(sym):
    r = requests.get('https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData',
                     params={'symbol': sym, 'scale': '5', 'ma': 'no', 'datalen': '48'}, headers=UA, timeout=12)
    return json.loads(r.text)
t0 = time.time()
with ThreadPoolExecutor(max_workers=16) as ex:
    res = list(ex.map(bars, codes))
el = time.time()-t0
now = datetime.now()
print('codes', len(codes), 'elapsed', round(el,2), 'per_code', round(el/len(codes),3))
tot = sum(len(x) for x in res)
print('bars total', tot)
import statistics
print('bytes sample', 7000, 'est MB for', len(codes), 'codes', round(tot*183/1e6,2))
lasts = sorted({x[-1]['day'] for x in res})
print('last bar labels', lasts[-2:])