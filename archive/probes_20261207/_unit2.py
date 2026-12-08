
import requests
H={'User-Agent':'Mozilla/5.0','Referer':'https://finance.sina.com.cn'}
r=requests.get('http://hq.sinajs.cn/list=sh600000',headers=H,timeout=10); r.encoding='gbk'
f=r.text.split('"')[1].split(',')
for i,v in enumerate(f): print(i,v)
print('---- tencent')
r2=requests.get('http://qt.gtimg.cn/q=sh600000',timeout=10); r2.encoding='gbk'
fl=r2.text.split('"')[1].split('~')
print('name',fl[1],'price',fl[3],'pre',fl[4],'bid1',fl[9],'bidq',fl[10],'ask1',fl[19],'askq',fl[20])
