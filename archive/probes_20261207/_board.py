
import sqlite3, statistics
c=sqlite3.connect('data/cache/kline_cache.db')
for code in ('302132','689009','600519','300750'):
    rows=c.execute("select date,close from kline_cache where code=? order by date",(code,)).fetchall()
    if not rows: print(code,'no rows'); continue
    rets=[]
    for i in range(1,len(rows)):
        p0=rows[i-1][1]; p1=rows[i][1]
        if p0 and p1: rets.append((p1-p0)/p0*100)
    rets.sort()
    print(code,'n',len(rets),'min %.2f'%rets[0],'max %.2f'%rets[-1],
          'p99 %.2f'%rets[int(len(rets)*0.99)],'p1 %.2f'%rets[int(len(rets)*0.01)])
