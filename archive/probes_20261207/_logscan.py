import os, re, glob
ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
logs = sorted(glob.glob(os.path.join(ROOT, 'data/logs/daily_job_2026*.log')))
pat = re.compile(r'(eod_stock_picker\.py 退出码|候选池|漂移样本|正式推荐状态|今日尾盘策略跳过|min_score 过滤清零)')
for p in logs:
    d = os.path.basename(p)[10:18]
    if d < '20261111':
        continue
    txt = open(p, encoding='utf-8', errors='ignore').read()
    hits = [ln.strip()[:140] for ln in txt.splitlines() if pat.search(ln)]
    print('==', d, 'hits', len(hits))
    for h in hits[:8]:
        print('   ', h)
