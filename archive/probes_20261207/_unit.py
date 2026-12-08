
import requests
H={'User-Agent':'Mozilla/5.0','Referer':'https://finance.sina.com.cn'}
r=requests.get('http://hq.sinajs.cn/list=sh600000,sz000001',headers=H,timeout=10); r.encoding='gbk'
sin={}
for line in r.text.strip().split('\n'):
    if '"' not in line: continue
    k=line.split('=')[0].strip().split('_')[-1]; f=line.split('"')[1].split(',')
    sin[k]=f
r2=requests.get('http://qt.gtimg.cn/q=sh600000,sz000001',timeout=10); r2.encoding='gbk'
for line in r2.text.strip().split('\n'):
    if '~' not in line: continue
    k=line.split('=')[0].strip().replace('v_',''); fl=line.split('"')[1].split('~')
    s=sin.get(k)
    print(k,'tenc vol',fl[6],'amt',fl[37],'(万元)','| sina vol',s[8],'amt',s[9])
    print('   ratio vol', float(fl[6])/float(s[8]) if float(s[8]) else None)
    print('   tenc amount(元)=', float(fl[37])*10000, ' sina amount=', float(s[9]))
