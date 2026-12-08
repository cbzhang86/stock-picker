import json, os, glob
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
cal = json.load(open(os.path.join(ROOT, 'data/cache/trade_calendar.json'), encoding='utf-8'))
y = cal.get('years') or {}
print('year keys', list(y.keys())[:5])
node = y.get('2026') or y.get(2026) or {}
if isinstance(node, dict):
    print('2026 keys', list(node.keys())[:6])
days = None
if isinstance(node, dict):
    for k in ('days', 'trading_days', 'dates', 'trading', 'open'):
        if k in node:
            days = node[k]; print('use', k, type(days).__name__); break
if days is None and isinstance(node, list):
    days = node
if isinstance(days, dict):
    days = [d for d, v in days.items() if v]
days = sorted(str(d)[:10] for d in (days or []))
sel = [d for d in days if d[:7] in ('2026-11', '2026-12')]
print('nov-dec count', len(sel), sel[:3], sel[-3:])
have = set(os.path.basename(p)[len('daily_job_'):-4] for p in glob.glob(os.path.join(ROOT, 'data/logs/daily_job_2026*.log')))
miss = [d for d in sel if d.replace('-', '') not in have]
print('trading days with NO log:', miss)
