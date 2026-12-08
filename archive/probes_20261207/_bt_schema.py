import os, sqlite3
import numpy as np, pandas as pd
os.chdir(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
c = sqlite3.connect('data/cache/backtest_cache.db')
print([r[0] for r in c.execute("select name from sqlite_master where type='table'")])
for t in [r[0] for r in c.execute("select name from sqlite_master where type='table'")]:
    print(t, c.execute('select count(*) from "%s"' % t).fetchone()[0])
c.close()
