
import json, time, requests
ROOT = r'C:\Users\Administrator\Documents\stock-picker-v2'
codes = json.load(open(ROOT + r'\data\cache\codes_cache.json', encoding='utf-8'))['codes']
sample = codes[:800]
t0 = time.time()
H = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://finance.sina.com.cn'}

# Sina 批量：一次 800 只
lst = ','.join(('sh' if c[0] == '6' else 'sz') + c for c in sample)
r = requests.get('http://hq.sinajs.cn/list=' + lst, headers=H, timeout=20)
r.encoding = 'gbk'
ok = 0
for line in r.text.strip().split('\n'):
    if '="' not in line:
        continue
    f = line.split('"')[1].split(',')
    if len(f) >= 32 and f[3]:
        ok += 1
print('SINA batch800 http=%s 有效=%d 耗时=%.2fs 字节=%d' % (r.status_code, ok, time.time() - t0, len(r.text)))
print('样本行:', r.text.strip().split('\n')[0][:160])

# 十亿级批次可行性：全市场需要几次
print('全市场 %d 只需 %.0f 次请求' % (len(codes), len(codes) / 800))

# 腾讯对照
t0 = time.time()
tl = ','.join(('sh' if c[0] == '6' else 'sz') + c for c in sample)
r2 = requests.get('http://qt.gtimg.cn/q=' + tl, timeout=20)
r2.encoding = 'gbk'
ok2 = sum(1 for line in r2.text.strip().split('\n') if '~' in line)
print('TENCENT batch800 有效=%d 耗时=%.2fs 字节=%d' % (ok2, time.time() - t0, len(r2.text)))
