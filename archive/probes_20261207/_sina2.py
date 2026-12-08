
import requests
H={'User-Agent':'Mozilla/5.0','Referer':'https://finance.sina.com.cn'}
url='http://hq.sinajs.cn/list=sh600000,sz302132,sh689009,sz000001'
r=requests.get(url,headers=H,timeout=10); r.encoding='gbk'
for line in r.text.strip().split('\n'):
    if '"' not in line: continue
    key=line.split('=')[0].strip(); body=line.split('"')[1]
    f=body.split(',')
    print(key, len(f))
    for i,v in enumerate(f):
        print('  ',i,repr(v))
    break
print('--- all keys ---')
for line in r.text.strip().split('\n'):
    if '"' not in line: continue
    key=line.split('=')[0].strip(); f=line.split('"')[1].split(',')
    print(key, f[0] if f else '', 'price=',f[3] if len(f)>3 else '', 'date=',f[30] if len(f)>30 else '', 'time=',f[31] if len(f)>31 else '')
print('--- tencent ---')
u2='http://qt.gtimg.cn/q=sh600000,sz302132,sh689009'
r2=requests.get(u2,timeout=10); r2.encoding='gbk'
for line in r2.text.strip().split('\n'):
    if '~' not in line: continue
    fl=line.split('"')[1].split('~')
    print(line.split('=')[0].strip(), len(fl), fl[1], fl[3], fl[30], fl[39], fl[45], fl[46])
