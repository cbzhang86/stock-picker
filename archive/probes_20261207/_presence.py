import os, re, sqlite3, glob
ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
K = os.path.join(ROOT, 'data/cache/kline_cache.db')
kc = sqlite3.connect(K)
days = [r[0] for r in kc.execute("SELECT DISTINCT date FROM kline_cache WHERE date>='2026-11-09' ORDER BY date").fetchall()]
kc.close()
logs = {os.path.basename(p)[10:18]: p for p in glob.glob(os.path.join(ROOT, 'data/logs/daily_job_2026*.log'))}
errpat = re.compile(r'(Traceback|Error|ERROR|失败|异常|熔断|退出码: [1-9])')
for d in days:
    key = d.replace('-', '')
    if key not in logs:
        print(key, 'NO LOG FILE'); continue
    txt = open(logs[key], encoding='utf-8', errors='ignore').read()
    eod = re.findall(r'eod_stock_picker\.py 退出码: (\d+) \| 耗时 ([0-9.]+)s', txt)
    nlines = len(txt.splitlines())
    errs = [ln.strip()[:110] for ln in txt.splitlines() if errpat.search(ln)][:3]
    print(key, 'lines', nlines, 'eod_runs', eod)
    for e in errs:
        print('     !', e)
