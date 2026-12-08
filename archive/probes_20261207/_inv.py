
import os, datetime
root = r'C:\Users\Administrator\Documents\stock-picker-v2\data'
rows = []
for dirpath, dirs, files in os.walk(root):
    for f in files:
        p = os.path.join(dirpath, f)
        try:
            m = os.path.getmtime(p)
            s = os.path.getsize(p)
        except OSError:
            continue
        rows.append((m, os.path.relpath(p, root), s))
rows.sort(reverse=True)
print('共 %d 个文件' % len(rows))
print('--- 最近 15 个 ---')
for m, r, s in rows[:15]:
    print(datetime.datetime.fromtimestamp(m).strftime('%Y-%m-%d %H:%M'), '%9.1fKB' % (s / 1024), r)
cut = datetime.datetime(2026, 12, 6).timestamp()
print('--- 大于 500KB 且停在 12-06 之前 ---')
for m, r, s in rows:
    if s > 500 * 1024 and m < cut:
        print(datetime.datetime.fromtimestamp(m).strftime('%Y-%m-%d %H:%M'), '%9.1fKB' % (s / 1024), r)
