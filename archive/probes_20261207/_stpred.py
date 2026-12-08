
import sqlite3, os
root = r'C:\Users\Administrator\Documents\stock-picker-v2\data'
st = set()
# 新标ST名单来自 universe 快照差集：12-05 有、12-08 没有
u = sqlite3.connect(os.path.join(root, 'cache', 'universe_v5.db'))
rows = u.execute("SELECT id, observed_at FROM universe_snapshot_v5 ORDER BY observed_at").fetchall()
old = set(r[0] for r in u.execute("SELECT code FROM universe_codes_v5 WHERE id=?", (rows[-2][0],)))
new = set(r[0] for r in u.execute("SELECT code FROM universe_codes_v5 WHERE id=?", (rows[-1][0],)))
gone = old - new
print('上一快照 %s %d 只 / 最新 %s %d 只 / 消失 %d 只' % (rows[-2][1], len(old), rows[-1][1], len(new), len(gone)))

p = sqlite3.connect(os.path.join(root, 'db', 'predictions.db'))
pr = p.execute("SELECT date, code, name, mode, score FROM predictions ORDER BY date").fetchall()
print('历史预测 %d 条，涉及 %d 只' % (len(pr), len(set(r[1] for r in pr))))
hit = [r for r in pr if r[1] in gone]
print('其中落在「消失名单」里的：%d 条' % len(hit))
for r in hit[:10]:
    print('   ', r)
kc = sqlite3.connect(os.path.join(root, 'cache', 'kline_cache.db'))
if gone:
    q = 'SELECT COUNT(DISTINCT code) FROM kline_cache WHERE code IN (%s)' % ','.join('?' * len(gone))
    print('消失名单里仍有日线的：%d 只' % kc.execute(q, tuple(gone)).fetchone()[0])
